"""Tool layer for the SmartCar Debug MCP bridge.

The AI never opens a serial port.  Every hardware access in this module goes
through the normal gateway HTTP API (``/api/v1/...``): variable indexes,
``latest``, ``workspace`` temporary watches and shared groups, LOG views, P1 history routes and
the existing ``workspace`` ``write`` action (RAM only).

The module only uses the Python standard library so that the stdio server can
run without the official MCP SDK.  Tests can inject any object with the small
``GatewayClient.request`` interface.
"""

from __future__ import annotations

import csv
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import re
import ssl
import struct
import time
from typing import Any, Mapping
from urllib import error as urlerror
from urllib import parse as urlparse
from urllib import request as urlrequest
import uuid

from . import __version__
from .index import MAX_ARTIFACT, MAX_INDEX


SERVER_NAME = "smartcar-debug-mcp"

# Gateway already enforces a 15 second TTL for temporary watches / temporary
# LOG subscriptions (workbench.TEMPORARY_WATCH_TTL, log_service).  MCP keeps
# the same fixed limit; there is no configurable longer lease.
TEMPORARY_TTL_MS = 15_000
MAX_SUBSCRIPTION_VARIABLES = 16
MAX_ACTIVE_SUBSCRIPTION_VARIABLES = 32
MAX_ACTIVE_DEVICES = 4
MAX_LOG_SITES = 32
MAX_WRITE_ITEMS = 8
MAX_READ_KEYS = 64
MAX_SEARCH_LIMIT = 200
DEFAULT_SEARCH_LIMIT = 50
DEFAULT_HISTORY_BASE = "/api/v1/history"

HISTORY_RESOURCES = ("sessions", "session", "segments", "samples", "events", "params", "stats")
HISTORY_FILTERS = {
    "sessions": {"device_id", "build_id", "session_id", "status", "incomplete", "origin",
                 "from_ms", "to_ms", "page", "page_size", "order"},
    "segments": {"session_id", "device_id", "build_id", "include_incomplete", "include_corrupt",
                 "verify", "page", "page_size"},
    "samples": {"device_id", "build_id", "session_id", "var_key", "var_keys", "call_site",
                "source", "line", "from_ms", "to_ms", "from_us", "to_us", "max_points",
                "include_incomplete", "include_corrupt", "page", "page_size", "order"},
    "events": {"device_id", "build_id", "session_id", "kind", "kinds", "var_key", "call_site",
               "source", "line", "file_key", "site_id", "actor", "request_id", "level", "text",
               "text_contains", "from_ms", "to_ms", "from_us", "to_us", "page", "page_size",
               "order"},
    "params": {"device_id", "build_id", "session_id", "var_key", "result", "actor",
               "request_id", "from_ms", "to_ms", "page", "page_size", "order"},
    "stats": {"device_id", "build_id", "session_id", "var_key", "var_keys", "call_site",
              "source", "line", "from_ms", "to_ms", "from_us", "to_us", "include_incomplete",
              "include_corrupt"},
}

_INT_ENCODINGS = {"signed", "unsigned", "signed_char", "unsigned_char"}


# ---------------------------------------------------------------------------
# Structured errors
# ---------------------------------------------------------------------------


class ToolError(Exception):
    """An expected tool-level failure with a stable, structured error code."""

    def __init__(self, code: str, message: str, *, details: dict | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = dict(details or {})

    def as_dict(self) -> dict:
        error = {"code": self.code, "message": self.message}
        if self.details:
            error["details"] = self.details
        return {"ok": False, "error": error}


def _invalid(message: str, **details) -> ToolError:
    return ToolError("INVALID_ARGUMENT", message, details=details)


# ---------------------------------------------------------------------------
# HTTP clients
# ---------------------------------------------------------------------------


class GatewayTransportError(Exception):
    """The gateway could not be reached or did not answer."""


class GatewayHttpError(Exception):
    """The gateway answered with a non-2xx HTTP status."""

    def __init__(self, status: int, method: str, route: str, *, detail: str = "",
                 payload: Any = None):
        self.status = status
        self.method = method
        self.route = route
        self.detail = detail
        self.payload = payload
        super().__init__(f"HTTP {status} on {method} {route}: {detail}")


class GatewayClient:
    """Minimal injectable HTTP client interface used by :class:`McpToolkit`."""

    def request(self, method: str, route: str, *, params: Mapping[str, Any] | None = None,
                body: Any = None) -> Any:
        raise NotImplementedError


class UrllibGatewayClient(GatewayClient):
    """Standard-library gateway HTTP client.

    ``base_url`` is normally ``http://127.0.0.1:8765`` for a local Host or
    ``https://<edge>:<port>`` for a paired Edge.  ``token`` is sent as a Bearer
    token when present (Edge pairing token); a private CA can be supplied with
    ``ca_file``.  Redirects are not used for API calls in this project.
    """

    def __init__(self, base_url: str, *, token: str = "", ca_file: str = "",
                 timeout: float = 10.0):
        if not isinstance(base_url, str) or not base_url.strip():
            raise ValueError("base_url 不能为空")
        if not isinstance(token, str):
            raise ValueError("token 必须是字符串")
        if type(timeout) not in (int, float) or not (0 < timeout <= 120):
            raise ValueError("timeout 必须在 0–120 秒之间")
        self.base_url = base_url.strip().rstrip("/")
        self.token = token
        self.ca_file = str(ca_file) if ca_file else ""
        self.timeout = float(timeout)
        self._ssl = None
        if ca_file:
            self._ssl = ssl.create_default_context(cafile=str(ca_file))
        elif self.base_url.lower().startswith("https://"):
            self._ssl = ssl.create_default_context()
        # Talk to the gateway directly: never route local/LAN API traffic
        # through an unrelated HTTP_PROXY inherited from the desktop.
        handlers = [urlrequest.ProxyHandler({})]
        if self._ssl is not None:
            handlers.append(urlrequest.HTTPSHandler(context=self._ssl))
        self._opener = urlrequest.build_opener(*handlers)

    def _url(self, route: str, params: Mapping[str, Any] | None) -> str:
        if route.startswith("http://") or route.startswith("https://"):
            url = route
        else:
            url = self.base_url + (route if route.startswith("/") else "/" + route)
        if params:
            clean = {key: value for key, value in params.items() if value is not None}
            if clean:
                url += ("&" if "?" in url else "?") + urlparse.urlencode(clean, doseq=True)
        return url

    def request(self, method: str, route: str, *, params: Mapping[str, Any] | None = None,
                body: Any = None) -> Any:
        method = method.upper()
        url = self._url(route, params)
        headers = {"Accept": "application/json",
                   "User-Agent": f"{SERVER_NAME}/{__version__}"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        data = None
        if isinstance(body, (bytes, bytearray, memoryview)):
            data = bytes(body)
            headers["Content-Type"] = "application/octet-stream"
        elif body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        request = urlrequest.Request(url, data=data, headers=headers, method=method)
        try:
            with self._opener.open(request, timeout=self.timeout) as response:
                raw = response.read()
        except urlerror.HTTPError as exc:
            raw = b""
            try:
                raw = exc.read()
            except OSError:
                pass
            finally:
                exc.close()
            payload = None
            detail = ""
            if raw:
                try:
                    payload = json.loads(raw.decode("utf-8", "replace"))
                except ValueError:
                    payload = None
                if isinstance(payload, dict) and "detail" in payload:
                    value = payload["detail"]
                    detail = value if isinstance(value, str) else json.dumps(
                        value, ensure_ascii=False)
                else:
                    detail = raw.decode("utf-8", "replace")[:500]
            raise GatewayHttpError(exc.code, method, route, detail=detail,
                                   payload=payload) from None
        except (urlerror.URLError, TimeoutError, OSError) as exc:
            reason = getattr(exc, "reason", exc)
            raise GatewayTransportError(
                f"无法连接网关 {self.base_url}：{type(reason).__name__}: {reason}") from None
        if not raw:
            return None
        try:
            return json.loads(raw.decode("utf-8", "replace"))
        except ValueError:
            raise GatewayTransportError("网关返回了非 JSON 响应") from None


# ---------------------------------------------------------------------------
# Small shared helpers
# ---------------------------------------------------------------------------


def _iso(epoch_ms: int) -> str:
    return datetime.fromtimestamp(epoch_ms / 1000, tz=timezone.utc).isoformat(
        timespec="milliseconds").replace("+00:00", "Z")


def _new_id(prefix: str) -> str:
    return prefix + uuid.uuid4().hex[:16]


def _request_id() -> str:
    return uuid.uuid4().hex


def normalize_client_id(value: str | None) -> str:
    """Return a gateway-accepted client id in the reserved ``mcp:`` namespace."""
    if value is None:
        return "mcp:" + uuid.uuid4().hex[:12]
    if not isinstance(value, str) or not value.strip():
        raise ValueError("client_id 不能为空")
    value = value.strip()
    if any(ord(char) < 0x20 for char in value):
        raise ValueError("client_id 不能包含控制字符")
    if not value.startswith("mcp:"):
        value = "mcp:" + value
    if len(value) > 100:
        raise ValueError("client_id 不能超过 100 个字符（含 mcp: 前缀）")
    return value


def default_history_routes(base: str = DEFAULT_HISTORY_BASE) -> dict[str, str]:
    base = (base or DEFAULT_HISTORY_BASE).rstrip("/")
    return {
        "sessions": base + "/sessions",
        "session": base + "/sessions/{session_id}",
        "segments": base + "/segments",
        "samples": base + "/samples",
        "events": base + "/events",
        "params": base + "/params",
        "stats": base + "/stats",
    }


def _require_str(value: Any, name: str, *, max_length: int = 300,
                 allow_empty: bool = False) -> str:
    if not isinstance(value, str):
        raise _invalid(f"{name} 必须是字符串")
    if not allow_empty and not value.strip():
        raise _invalid(f"{name} 不能为空")
    if len(value) > max_length:
        raise _invalid(f"{name} 过长（最多 {max_length} 个字符）")
    return value


def _optional_str(value: Any, name: str, *, max_length: int = 300) -> str | None:
    if value is None:
        return None
    return _require_str(value, name, max_length=max_length)


def _require_int(value: Any, name: str, *, minimum: int, maximum: int) -> int:
    if type(value) is not int:
        raise _invalid(f"{name} 必须是整数")
    if not minimum <= value <= maximum:
        raise _invalid(f"{name} 必须在 {minimum}–{maximum} 之间")
    return value


def _optional_int(value: Any, name: str, *, minimum: int, maximum: int,
                  default: int | None = None) -> int | None:
    if value is None:
        return default
    return _require_int(value, name, minimum=minimum, maximum=maximum)


def _optional_bool(value: Any, name: str) -> bool | None:
    if value is None:
        return None
    if type(value) is not bool:
        raise _invalid(f"{name} 必须是布尔值")
    return value


def _require_list(value: Any, name: str, *, minimum: int = 0, maximum: int) -> list:
    if not isinstance(value, list):
        raise _invalid(f"{name} 必须是数组")
    if not minimum <= len(value) <= maximum:
        raise _invalid(f"{name} 数量必须在 {minimum}–{maximum} 之间")
    return value


def _normalize_value(meta: Mapping[str, Any], value: Any, endian: str) -> tuple[Any, Any]:
    """Mirror ``Variable.encode`` enough to pre-validate and predict readback.

    Returns ``(value_to_send, expected_readback)``.  The gateway still performs
    its own encoding, range check and independent MCU READ; this only lets MCP
    reject bad input before any write is attempted.
    """
    encoding = meta.get("encoding")
    size = meta.get("size")
    if type(size) is not int or not 1 <= size <= 8:
        raise ValueError("变量索引中的 size 无效")
    if endian not in {"little", "big"}:
        raise ValueError("变量索引中的字节序无效")
    fmt = "<" if endian == "little" else ">"
    if encoding == "float":
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError("浮点变量需要有限数字")
        candidate = float(value)
        if not math.isfinite(candidate):
            raise ValueError("浮点变量需要有限数字")
        fmt += "f"
        try:
            packed = struct.pack(fmt, candidate)
        except (struct.error, OverflowError):
            raise ValueError("浮点值超出 32 位 float 范围") from None
        expected = struct.unpack(fmt, packed)[0]
        if not math.isfinite(expected):
            raise ValueError("浮点值超出 32 位 float 范围")
        return expected, expected
    if encoding == "boolean":
        if isinstance(value, bool):
            number = int(value)
        elif type(value) is int and value in (0, 1):
            number = value
        elif isinstance(value, str) and value.strip().lower() in {"true", "false", "1", "0"}:
            number = int(value.strip().lower() in {"true", "1"})
        else:
            raise ValueError("布尔变量应为 true/false/1/0")
        return number, number
    if encoding in _INT_ENCODINGS:
        if isinstance(value, bool):
            raise ValueError("整型变量不接受布尔值")
        if type(value) is int:
            number = value
        elif isinstance(value, str):
            try:
                number = int(value.strip(), 0)
            except ValueError:
                raise ValueError("整型变量需要十进制或 0x 十六进制整数") from None
        else:
            raise ValueError("整型变量需要整数")
        bits = size * 8
        if encoding.startswith("signed"):
            low, high = -(1 << (bits - 1)), (1 << (bits - 1)) - 1
        else:
            low, high = 0, (1 << bits) - 1
        if not low <= number <= high:
            raise ValueError(f"整数值超出变量范围 {low}–{high}")
        return number, number
    raise ValueError("不支持的变量编码")


# ---------------------------------------------------------------------------
def _schema(properties: dict | None = None, required: list[str] | None = None) -> dict:
    schema = {"type": "object", "properties": properties or {}}
    if required:
        schema["required"] = required
    return schema


_SUBSCRIBE_VARIABLES = {
    "type": "object",
    "minProperties": 1,
    "maxProperties": MAX_SUBSCRIPTION_VARIABLES,
    "additionalProperties": {"type": "integer", "minimum": 1, "maximum": 65535},
    "description": "变量稳定 key → 采样周期 ms；周期不能快于设备 min_period。",
}


_GROUP_CONTEXT = {
    "type": "object",
    "description": "原样传入 smartcar_list_groups 或上次成功编辑返回的 context。冲突后重新读取并核对。",
    "properties": {
        "device_id": {"type": "string"}, "session_id": {"type": "string"}, "scheme_id": {"type": "string"},
        "index_digest": {"type": ["string", "null"]}, "groups_revision": {"type": "integer"},
    },
    "required": ["device_id", "session_id", "scheme_id", "index_digest", "groups_revision"],
    "additionalProperties": False,
}
_GROUP_DEVICE = {"device_id": {"type": "string"}}
_GROUP_EDIT = {**_GROUP_DEVICE, "context": _GROUP_CONTEXT}
_GROUP_TARGET = {**_GROUP_EDIT, "group_id": {"type": "string"}}
_GROUP_SETTINGS = {
    "name": {"type": "string", "maxLength": 64},
    "order": {"type": "integer", "minimum": 0, "description": "在当前固件组列表中的位置，从 0 开始"},
    "enabled": {"type": "boolean", "description": "本次连接开启变量组"},
    "default_enabled": {"type": "boolean", "description": "下次连接默认开启变量组"},
    "log_enabled": {"type": "boolean", "description": "本次连接开启日志组"},
    "default_log_enabled": {"type": "boolean", "description": "下次连接默认开启日志组"},
    "log_period_ms": {"type": "integer", "minimum": 1, "maximum": 65535},
    "log_alarm": {"type": "boolean"},
    "variables": {**_SUBSCRIBE_VARIABLES, "maxProperties": 32,
                  "description": "新增或改周期的变量 key → 毫秒。未指定的成员不变。"},
    "add_log_sites": {"type": "array", "items": {"type": "string"}, "maxItems": 48,
                      "description": "smartcar_list_log_sites 返回的稳定 key（file_key:line），不用数字 id"},
}


TOOL_SPECS: dict[str, dict] = {
    "smartcar_status": {
        "handler": "status",
        "description": (
            "查看 MCP 身份、网关状态、历史路由和工作台允许修改的变量。"
        ),
        "inputSchema": _schema(),
    },
    "smartcar_list_devices": {
        "handler": "list_devices",
        "description": (
            "列出网关设备：device_id、在线、会话 session_id、固件 build_id、活动索引 digest、"
            "传输方式、选中状态、采样新鲜度与控制权占用。写授权和临时订阅都以这里的 "
            "session_id / active_index 绑定。只读。"
        ),
        "inputSchema": _schema(),
    },
    "smartcar_search_variables": {
        "handler": "search_variables",
        "description": (
            "搜索固件变量索引（按名称/文件/类型等）。可指定 device_id 用其活动索引，或指定 "
            "index_digest；都不指定时扫描最近导入的索引（最多 8 份）。query 匹配 key/name/file/"
            "type_name；name/file/type/encoding 为额外子串过滤。分页返回。只读。"
        ),
        "inputSchema": _schema({
            "query": {"type": "string", "description": "子串，匹配 key/name/file/type_name（不区分大小写）"},
            "name": {"type": "string", "description": "子串，匹配 key 或 name"},
            "file": {"type": "string", "description": "源文件路径子串（/ 分隔，不区分大小写）"},
            "type": {"type": "string", "description": "类型子串，匹配 type_name 或 encoding"},
            "encoding": {"type": "string", "description": "encoding 精确匹配（float/unsigned/signed/boolean 等）"},
            "device_id": {"type": "string", "description": "用该设备的活动索引搜索"},
            "index_digest": {"type": "string", "description": "直接指定索引 digest"},
            "writable": {"type": "boolean"},
            "readable": {"type": "boolean"},
            "limit": {"type": "integer", "minimum": 1, "maximum": MAX_SEARCH_LIMIT, "default": DEFAULT_SEARCH_LIMIT},
            "offset": {"type": "integer", "minimum": 0, "default": 0},
        }),
    },
    "smartcar_read_values": {
        "handler": "read_values",
        "description": (
            "读取 /api/v1/latest 最近采样缓存中的实时值（不额外发 READ 命令）。省略 device_id "
            "时返回所有在线设备；keys 省略时返回该设备全部已采样变量。未采样变量不会出现，"
            "可先用 smartcar_subscribe 限时订阅。返回 session、索引、采样年龄与 stale 标志。只读。"
        ),
        "inputSchema": _schema({
            "device_id": {"type": "string"},
            "keys": {"type": "array", "items": {"type": "string"}, "maxItems": MAX_READ_KEYS,
                     "description": "最多 64 个变量 key；省略表示该设备全部已采样变量"},
        }),
    },
    "smartcar_list_log_sites": {
        "handler": "list_log_sites",
        "description": (
            "列出当前固件已验证的 LOG 调用点（目录）：id/source/line/key/format。可先按 query/file "
            "过滤再分页；获取到的 id 用于 smartcar_subscribe_logs，分组编辑用稳定 key（file_key:line）。group_sites 为已开启日志组的调用点。只读。"
        ),
        "inputSchema": _schema({
            "device_id": {"type": "string"},
            "query": {"type": "string", "description": "匹配 source/line/format"},
            "file": {"type": "string", "description": "源文件路径子串"},
            "limit": {"type": "integer", "minimum": 1, "maximum": 200, "default": 100},
            "offset": {"type": "integer", "minimum": 0, "default": 0},
        }, ["device_id"]),
    },
    "smartcar_query_logs": {
        "handler": "query_logs",
        "description": (
            "查询网关 LOG 有界内存缓存（每设备受验证目录，最多约 200 条，非持久历史）中当前对 "
            "AI 可见的记录：persistent 方案规则 + AI 自己临时订阅的站点。可用 site_ids 过滤；"
            "默认 tail=true 返回末 limit 条。持久历史请用 smartcar_query_history。只读。"
        ),
        "inputSchema": _schema({
            "device_id": {"type": "string"},
            "site_ids": {"type": "array", "items": {"type": "integer", "minimum": 1},
                         "maxItems": 48, "description": "调用点 id 列表（来自 smartcar_list_log_sites）"},
            "limit": {"type": "integer", "minimum": 1, "maximum": 200, "default": 50},
            "tail": {"type": "boolean", "default": True},
            "include_catalog": {"type": "boolean", "default": False,
                                "description": "同时返回完整调用点目录（可能较大）"},
        }, ["device_id"]),
    },
    "smartcar_subscribe": {
        "handler": "subscribe",
        "description": (
            "为 AI 自己新建/合并限时变量采样需求（watch_temporary）。独立于人工：使用保留的 "
            "client_id=mcp:*，不改方案、不改持久 Watch、不写配置 revision。网关固定 TTL 15 秒，"
            "需每 ~5 秒 smartcar_renew_subscription；停止续约 15 秒后自动清理；退出/释放会逐项撤销。"
            f"上限：单次/单设备 {MAX_SUBSCRIPTION_VARIABLES} 个变量，总计 {MAX_ACTIVE_SUBSCRIPTION_VARIABLES} 个、"
            f"最多 {MAX_ACTIVE_DEVICES} 台设备。返回 subscription_id、entries 与到期时间。"
        ),
        "inputSchema": _schema({
            "device_id": {"type": "string"},
            "variables": _SUBSCRIBE_VARIABLES,
            "session_id": {"type": "string", "description": "可选；必须等于当前设备会话，否则拒绝"},
            "index_digest": {"type": "string", "description": "可选；必须等于当前活动索引，否则拒绝"},
        }, ["device_id", "variables"]),
    },
    "smartcar_renew_subscription": {
        "handler": "renew_subscription",
        "description": (
            "续约 AI 自己的变量限时订阅（watch_renew），并同步网关返回的 entries。若网关返回空 "
            "entries（已过期/会话切换），返回 SUBSCRIPTION_EXPIRED，需要重新 subscribe。"
        ),
        "inputSchema": _schema({
            "subscription_id": {"type": "string"},
            "device_id": {"type": "string", "description": "二选一：subscription_id 或 device_id"},
        }),
    },
    "smartcar_release_subscription": {
        "handler": "release_subscription",
        "description": (
            "释放 AI 自己的变量限时订阅：省略 keys 释放整份订阅，指定 keys 只移除这些变量。"
            "只撤销 mcp:* 自己的临时需求，不影响人工/其他客户端/方案/录制。释放后返回剩余 entries。"
        ),
        "inputSchema": _schema({
            "subscription_id": {"type": "string"},
            "device_id": {"type": "string"},
            "keys": {"type": "array", "items": {"type": "string"}, "maxItems": MAX_SUBSCRIPTION_VARIABLES,
                     "description": "只释放这些变量；省略则释放整份订阅"},
        }),
    },
    "smartcar_list_subscriptions": {
        "handler": "list_subscriptions",
        "description": "列出 MCP 进程当前持有的变量/LOG 限时订阅及其剩余时间（本地视图，网关为准）。只读。",
        "inputSchema": _schema(),
    },
    "smartcar_subscribe_logs": {
        "handler": "subscribe_logs",
        "description": (
            "为 AI 自己建立/合并 LOG 临时订阅（POST /api/v1/logs，persistent 永远 false，"
            "不改方案/持久 LOG 规则）。站点 id 必须来自当前已验证目录，最多 32 个；周期 1–65535 ms。"
            "网关固定 TTL 15 秒，需 smartcar_renew_logs；退出/释放会清空 AI 自己的临时站点。"
        ),
        "inputSchema": _schema({
            "device_id": {"type": "string"},
            "sites": {"type": "array", "items": {"type": "integer", "minimum": 1},
                      "minItems": 1, "maxItems": MAX_LOG_SITES,
                      "description": "调用点 id（来自 smartcar_list_log_sites）"},
            "period_ms": {"type": "integer", "minimum": 1, "maximum": 65535, "default": 100},
            "alarm": {"type": "boolean", "default": False},
            "session_id": {"type": "string"},
            "index_digest": {"type": "string"},
        }, ["device_id", "sites"]),
    },
    "smartcar_renew_logs": {
        "handler": "renew_logs",
        "description": "续约 AI 自己的 LOG 临时订阅（action=renew）。返回网关确认的站点；过期返回 SUBSCRIPTION_EXPIRED。",
        "inputSchema": _schema({
            "subscription_id": {"type": "string"},
            "device_id": {"type": "string"},
        }),
    },
    "smartcar_release_logs": {
        "handler": "release_logs",
        "description": (
            "释放 AI 自己的 LOG 临时订阅：省略 sites 释放全部临时站点，指定 sites 只移除这些。"
            "用 action=select + 剩余站点（或空列表）重写自己的临时规则，不改方案/持久规则。"
        ),
        "inputSchema": _schema({
            "subscription_id": {"type": "string"},
            "device_id": {"type": "string"},
            "sites": {"type": "array", "items": {"type": "integer", "minimum": 1},
                      "maxItems": MAX_LOG_SITES, "description": "只释放这些站点 id；省略则释放全部"},
        }),
    },
    "smartcar_query_history": {
        "handler": "query_history",
        "description": (
            "查询 P1 录制历史（只读，可配置 route；默认 GET /api/v1/history/*）。resource: "
            "sessions（会话列表）、session（单个会话，需 filters.session_id）、segments（分段）、"
            "samples（样本，分页/降采样/缺口）、events（LOG/参数/缺口等事件）、params（调参前后值）、"
            "stats（统计）。filters 直接作为 P1 查询参数；允许字段见 docs/后端-P2-接口说明.md。"
            "指定 device_id 和 scope=library 可查看该网关全部设备与固件的录制。"
            "例如 sessions: device_id/session_id/status/incomplete/origin/from_ms/to_ms/page/"
            "page_size/order；samples: session_id/var_key/var_keys/from_ms/to_ms/max_points/"
            "page/page_size/order。若 P1 路由尚未接线返回 P1_HISTORY_UNAVAILABLE。"
        ),
        "inputSchema": _schema({
            "resource": {"type": "string", "enum": list(HISTORY_RESOURCES), "default": "sessions"},
            "filters": {"type": "object", "additionalProperties": True,
                        "description": "P1 查询参数（键值对；布尔用 true/false，列表可逗号分隔或数组）"},
        }),
    },
    "smartcar_write_authorization_status": {
        "handler": "write_authorization_status",
        "description": (
            "查看当前设备在工作台勾选的 MCP 可写变量。只读。"
        ),
        "inputSchema": _schema(),
    },
    "smartcar_write_parameters": {
        "handler": "write_parameters",
        "description": (
            "仅修改工作台勾选的变量，逐项写 RAM 并核对读回值。persist=true 时使用同一授权集合"
            "继续保存到车端 Flash 并核对 flash=saved；失败即停止。"
        ),
        "inputSchema": _schema({
            "device_id": {"type": "string"},
            "items": {
                "type": "array", "minItems": 1, "maxItems": MAX_WRITE_ITEMS,
                "items": {
                    "type": "object",
                    "properties": {
                        "key": {"type": "string", "description": "变量稳定 key（必须在授权白名单）"},
                        "value": {"type": ["number", "integer", "string", "boolean"],
                                  "description": "新值；整数可用十进制或 0x 字符串，浮点需有限"},
                    },
                    "required": ["key", "value"],
                    "additionalProperties": False,
                },
            },
            "session_id": {"type": "string", "description": "可选；必须等于当前设备会话"},
            "index_digest": {"type": "string", "description": "可选；必须等于当前活动索引"},
            "persist": {"type": "boolean", "default": False,
                        "description": "true 时写 RAM 后保存到车端 Flash；沿用同一变量授权"},
        }, ["device_id", "items"]),
    },
    "smartcar_list_groups": {
        "handler": "list_groups",
        "description": "查看指定设备当前方案、分组成员、变量和 LOG 独立开关及默认值。manual_watch 是人工监听。编辑前读取 context。",
        "inputSchema": _schema(_GROUP_DEVICE, ["device_id"]),
    },
    "smartcar_create_group": {
        "handler": "create_group",
        "description": "在当前方案新建共享分组，可同时添加变量和 LOG。四个开关默认关闭。成员持久保存，不影响手动监听。",
        "inputSchema": _schema({**_GROUP_EDIT, **_GROUP_SETTINGS}, ["device_id", "context", "name"]),
    },
    "smartcar_update_group": {
        "handler": "update_group",
        "description": "按 group_id 局部编辑共享分组。传单个 ID 可改设置及成员。传 ID 数组可一次增删多个组的变量和日志，已有成员保留原周期。",
        "inputSchema": _schema({
            **_GROUP_EDIT, **_GROUP_SETTINGS,
            "group_id": {"oneOf": [{"type": "string"}, {"type": "array", "items": {"type": "string"},
                                                      "minItems": 1, "maxItems": 32, "uniqueItems": True}]},
            "remove_variables": {"type": "array", "items": {"type": "string"}, "maxItems": 32},
            "remove_log_sites": {"type": "array", "items": {"type": "string"}, "maxItems": 48},
        }, ["device_id", "context", "group_id"]),
    },
    "smartcar_delete_group": {
        "handler": "delete_group",
        "description": "删除整个共享分组及其变量和日志成员，其他组和手动监听保留。仅关闭监听请用 update_group。",
        "inputSchema": _schema(_GROUP_TARGET, ["device_id", "context", "group_id"]),
    },
    "smartcar_manage_flash": {
        "handler": "manage_flash",
        "description": (
            "查看车端 Flash 保存记录和当前启动覆盖表，或移除一个已被 MCP 授权的启动覆盖项。"
            "remove 只移除 Flash 启动覆盖，不改当前 RAM；需要控制权时会自动取得并释放。"
        ),
        "inputSchema": _schema({
            "action": {"type": "string", "enum": ["list", "remove"], "default": "list"},
            "device_id": {"type": "string"},
            "session_id": {"type": "string"},
            "index_digest": {"type": "string"},
            "key": {"type": "string", "description": "变量稳定 key，remove 必填"},
            "expected_hex": {"type": "string", "description": "启动覆盖项当前原始值，remove 必填"},
        }, ["action"]),
    },
    "smartcar_set_write_permissions": {
        "handler": "set_write_permissions",
        "description": (
            "打开或关闭当前选中设备、当前活动索引下指定变量的 MCP 写权限。"
            "同一个允许集合同时覆盖 RAM 与 Flash 写入/启动覆盖移除。"
        ),
        "inputSchema": _schema({
            "device_id": {"type": "string"},
            "session_id": {"type": "string"},
            "index_digest": {"type": "string"},
            "keys": {"type": "array", "items": {"type": "string"}, "minItems": 1,
                     "maxItems": 64, "uniqueItems": True},
            "allowed": {"type": "boolean"},
        }, ["device_id", "keys", "allowed"]),
    },
    "smartcar_control_device": {
        "handler": "control_device",
        "description": (
            "扫描和连接串口、断开、重连、切换设备、加入远程 Edge 或恢复托管。"
            "connect 可选 usb_cdc 或 uart，UART 请指定 8N1 波特率。SPI 只可恢复 Linux 上已配置的 Edge。"
            "加入一块板可能返回 MCU 和 Linux 两个 connected_devices。"
            "会改变真实设备连接，调用前核对 endpoint、device_id 与会话。"
        ),
        "inputSchema": _schema({
            "action": {"type": "string",
                       "enum": ["ports", "connect", "disconnect", "reconnect", "select",
                                "join_edge", "recover"]},
            "device_id": {"type": "string"},
            "session_id": {"type": "string"},
            "stable_id": {"type": "string"},
            "port": {"type": "string"},
            "baud": {"type": "integer", "minimum": 1200, "maximum": 4000000},
            "transport": {"type": "string", "enum": ["usb_cdc", "uart"]},
            "endpoint": {"type": "string"},
            "edge_id": {"type": "string"},
            "alias": {"type": "string"},
        }, ["action"]),
    },
    "smartcar_manage_firmware": {
        "handler": "manage_firmware",
        "description": (
            "列出候选索引、从本地 ELF/AXF 文件导入并解析索引、绑定到设备，或把已解析索引"
            "同步到当前选中且在线的远程 MCU。import_elf 无需连接设备。sync_edge 不会绑定或烧录固件。"
        ),
        "inputSchema": _schema({
            "action": {"type": "string", "enum": ["list", "import_elf", "bind", "sync_edge"]},
            "path": {"type": "string", "description": "import_elf 的本地 ELF/AXF 路径"},
            "index_digest": {"type": "string"},
            "device_id": {"type": "string"},
            "session_id": {"type": "string"},
        }, ["action"]),
    },
    "smartcar_manage_scheme": {
        "handler": "manage_scheme",
        "description": (
            "管理完整监听方案：列出、新建、加载、复制、重命名、保存快照、删除、导入、导出，"
            "以及设置或移除当前设备的波形采样(plot)和收藏(favorite)。"
        ),
        "inputSchema": _schema({
            "action": {"type": "string",
                       "enum": ["list", "create", "load", "copy", "rename", "save",
                                "delete", "export", "import", "plot", "favorite"]},
            "name": {"type": "string"},
            "source": {"type": "string"},
            "scheme_id": {"type": "string"},
            "document": {"type": "object"},
            "path": {"type": "string", "description": "import 时可从本地 JSON 文件读取方案"},
            "device_id": {"type": "string"},
            "session_id": {"type": "string"},
            "key": {"type": "string"},
            "period": {"type": ["integer", "null"], "minimum": 1, "maximum": 65535},
            "enabled": {"type": "boolean", "description": "favorite 是否加入收藏"},
        }, ["action"]),
    },
    "smartcar_control_recording": {
        "handler": "control_recording",
        "description": (
            "查看录制状态、开始/停止 Edge 录制，或删除一条已停止会话的 MCAP 分段。"
            "stop 会校验当前录制会话；删除操作需要精确的文件名和大小。"
        ),
        "inputSchema": _schema({
            "action": {"type": "string", "enum": ["status", "start", "stop", "remove_segment"]},
            "device_id": {"type": "string"},
            "session_id": {"type": "string"},
            "recording_session_id": {"type": "string"},
            "name": {"type": "string"},
            "size_bytes": {"type": "integer", "minimum": 0},
        }, ["action"]),
    },
    "smartcar_manage_retention": {
        "handler": "manage_retention",
        "description": (
            "查看、更新自动保留策略或立即运行一次保留扫描。可调整开关、间隔、保留最近会话数、"
            "总配额、最小空闲空间、触发/目标比例和是否要求先归档。"
        ),
        "inputSchema": _schema({
            "action": {"type": "string", "enum": ["status", "update", "run"], "default": "status"},
            "enabled": {"type": "boolean"},
            "interval_seconds": {"type": "number", "exclusiveMinimum": 0},
            "keep_recent_sessions": {"type": "integer", "minimum": 0},
            "record_quota": {"type": "integer", "minimum": 0},
            "min_free_bytes": {"type": "integer", "minimum": 0},
            "trigger_ratio": {"type": "number", "exclusiveMinimum": 0, "maximum": 1},
            "target_ratio": {"type": "number", "exclusiveMinimum": 0, "maximum": 1},
            "archive_required": {"type": "boolean"},
        }, ["action"]),
    },
    "smartcar_archive_history": {
        "handler": "archive_history",
        "description": (
            "把录制历史增量归档到 MCP 所在电脑的指定目录（会话、MCAP、事件，可选样本）。"
            "不启动/停止录制，不删除 Edge 原始文件，并返回完整性报告。"
        ),
        "inputSchema": _schema({
            "device_id": {"type": "string"},
            "destination": {"type": "string", "description": "PC 端归档根目录"},
            "session_ids": {"type": "array", "items": {"type": "string"}, "maxItems": 200},
            "build_id": {"type": "string"},
            "include_samples": {"type": "boolean", "default": False},
            "include_events": {"type": "boolean", "default": True},
            "include_incomplete": {"type": "boolean", "default": False},
            "include_corrupt": {"type": "boolean", "default": True},
        }, ["destination"]),
    },
    "smartcar_export_history": {
        "handler": "export_history",
        "description": (
            "把历史查询结果导出为本地 UTF-8 CSV 表格，可用 filters 限定设备、会话、时间、变量或事件。"
            "支持 sessions/segments/samples/events/params/stats。"
        ),
        "inputSchema": _schema({
            "resource": {"type": "string",
                         "enum": ["sessions", "segments", "samples", "events", "params", "stats"]},
            "path": {"type": "string", "description": "CSV 输出路径"},
            "filters": {"type": "object", "additionalProperties": True},
            "max_rows": {"type": "integer", "minimum": 1, "maximum": 100000, "default": 10000},
        }, ["resource", "path"]),
    },
    "smartcar_manage_annotation": {
        "handler": "manage_annotation",
        "description": (
            "通过网关管理变量标注：列表/搜索、读取、创建或更新、删除、恢复修订、查看修订历史"
            "和用本地规则生成不落库建议。suggest 不调用云端模型。"
            "当前设备为远程香橙派时自动代理到香橙派标注库。"
            "覆盖受保护标注时仍要求显式 force。"
        ),
        "inputSchema": _schema({
            "action": {"type": "string",
                       "enum": ["list", "get", "upsert", "delete", "restore", "revisions", "suggest"],
                       "default": "list"},
            "build_id": {"type": "string"},
            "var_key": {"type": "string"},
            "fields": {"type": "object", "additionalProperties": True,
                       "description": "upsert 的标注字段，如 display_name/unit/description/tags/range/enum_labels"},
            "expected_revision": {"type": ["integer", "null"], "minimum": 0},
            "force": {"type": "boolean", "default": False},
            "revision": {"type": "integer", "minimum": 1},
            "query": {"type": "string"},
            "tag": {"type": "string"},
            "file": {"type": "string"},
            "provenance": {"type": "string"},
            "limit": {"type": "integer", "minimum": 1, "maximum": 500, "default": 50},
            "offset": {"type": "integer", "minimum": 0, "default": 0},
            "source_text": {"type": "string"},
            "var": {"type": "object", "additionalProperties": True},
        }, ["action"]),
    },
    "smartcar_organize_variables": {
        "handler": "organize_variables",
        "description": (
            "按搜索条件批量整理变量：把匹配变量加入一个或多个命名分组，并/或在现有标注上合并标签。"
            "可先 dry_run=true 预览；默认最多 64 个匹配项，超出会拒绝。已有组成员周期、标注字段和其他标签保持不变。"
        ),
        "inputSchema": _schema({
            "device_id": {"type": "string"},
            "query": {"type": "string", "description": "匹配 key/name/file/type_name 的子串"},
            "name": {"type": "string"},
            "file": {"type": "string"},
            "type": {"type": "string"},
            "encoding": {"type": "string"},
            "writable": {"type": "boolean"},
            "readable": {"type": "boolean"},
            "groups": {"type": "array", "items": {"type": "string"}, "maxItems": 8,
                       "description": "目标分组名称或已有 group_id；不存在时按名称创建"},
            "create_groups": {"type": "boolean", "default": True},
            "period_ms": {"type": "integer", "minimum": 1, "maximum": 65535,
                          "description": "新增组成员周期；省略时用设备最小周期或 20 ms"},
            "tags": {"type": "array", "items": {"type": "string", "maxLength": 64},
                     "maxItems": 32, "description": "追加到匹配变量标注上的标签"},
            "dry_run": {"type": "boolean", "default": False},
            "max_matches": {"type": "integer", "minimum": 1, "maximum": 200, "default": 64},
        }, []),
    },
}


def tool_definitions() -> list[dict]:
    """MCP ``tools/list`` shape (fresh copies so callers cannot mutate specs)."""
    return [
        {"name": name, "description": spec["description"],
         "inputSchema": json.loads(json.dumps(spec["inputSchema"], ensure_ascii=False))}
        for name, spec in TOOL_SPECS.items()
    ]


TOOL_NAMES = tuple(TOOL_SPECS)


# ---------------------------------------------------------------------------
# Toolkit
# ---------------------------------------------------------------------------


class McpToolkit:
    """All MCP tool implementations.

    Parameters
    ----------
    client:
        Object with ``request(method, route, params=..., body=...)``; the
        default production path uses :class:`UrllibGatewayClient`.
    client_id:
        Reserved namespace ``mcp:<id>``; generated per process when omitted.
    history_base / history_routes:
        P1 history route configuration (base or per-resource overrides).
    clock / monotonic:
        Injectable time functions for deterministic tests.
    """

    def __init__(self, client: GatewayClient, *, client_id: str | None = None,
                 history_base: str = DEFAULT_HISTORY_BASE,
                 history_routes: Mapping[str, str] | None = None,
                 clock=None, monotonic=None, audit_path=None):
        self.audit_path = Path(audit_path) if audit_path else None
        self.client = client
        self.client_id = normalize_client_id(client_id)
        routes = default_history_routes(history_base)
        if history_routes:
            for name, route in history_routes.items():
                if name not in HISTORY_RESOURCES:
                    raise ValueError(f"未知历史路由资源：{name}")
                if not isinstance(route, str) or not route.strip():
                    raise ValueError(f"历史路由 {name} 必须是非空字符串")
                routes[name] = route
        self.history_routes = routes
        self.clock = clock or time.time
        self.monotonic = monotonic or time.monotonic
        self._subscriptions: dict[str, dict] = {}
        self._log_subscriptions: dict[str, dict] = {}
        self._control: dict | None = None
        self._closed = False
        self._close_report: dict | None = None

    # -- time -------------------------------------------------------------

    def _now(self) -> float:
        return float(self.clock())

    def _now_ms(self) -> int:
        return int(self._now() * 1000)

    def _mono(self) -> float:
        return float(self.monotonic())

    # -- gateway calls ----------------------------------------------------

    def _call(self, method: str, route: str, *, params: Mapping[str, Any] | None = None,
              body: Any = None, not_found: tuple[str, str] | None = None) -> Any:
        try:
            return self.client.request(method, route, params=params, body=body)
        except GatewayTransportError as exc:
            raise ToolError("GATEWAY_UNAVAILABLE", f"无法连接网关：{exc}",
                            details={"route": route}) from None
        except GatewayHttpError as exc:
            details = {"status": exc.status, "route": route, "gateway_detail": exc.detail}
            if exc.status == 404 and not_found:
                raise ToolError(not_found[0], not_found[1], details=details) from None
            if exc.status in (401, 403):
                raise ToolError(
                    "GATEWAY_FORBIDDEN",
                    f"网关拒绝访问（HTTP {exc.status}）：{exc.detail or '检查 TOKEN/配对/本机限制'}",
                    details=details) from None
            if exc.status == 404:
                raise ToolError("NOT_FOUND", f"网关找不到资源：{exc.detail or route}",
                                details=details) from None
            if exc.status == 405:
                raise ToolError("UNSUPPORTED_GATEWAY",
                                f"网关不支持 {method} {route}（HTTP 405）；请检查网关版本/路由",
                                details=details) from None
            if exc.status == 409:
                raise ToolError("GATEWAY_CONFLICT", f"网关拒绝操作（冲突）：{exc.detail}",
                                details=details) from None
            if exc.status == 422:
                raise ToolError("GATEWAY_REJECTED", f"网关拒绝请求：{exc.detail}",
                                details=details) from None
            if exc.status and exc.status >= 500:
                raise ToolError("GATEWAY_ERROR", f"网关内部错误（HTTP {exc.status}）：{exc.detail}",
                                details=details) from None
            raise ToolError("GATEWAY_HTTP_ERROR",
                            f"网关返回 HTTP {exc.status}：{exc.detail}", details=details) from None

    def _snapshot(self) -> dict:
        snapshot = self._call("GET", "/api/v1/workspace")
        if not isinstance(snapshot, dict) or not isinstance(snapshot.get("devices"), list):
            raise ToolError("GATEWAY_PROTOCOL_ERROR",
                            "网关 /api/v1/workspace 返回格式不符合预期")
        return snapshot

    @staticmethod
    def _find_device(snapshot: dict, device_id: str) -> dict:
        for device in snapshot["devices"]:
            if isinstance(device, dict) and device.get("device_id") == device_id:
                return device
        known = [item.get("device_id") for item in snapshot["devices"] if isinstance(item, dict)]
        raise ToolError("DEVICE_NOT_FOUND", f"找不到设备 {device_id!r}",
                        details={"devices": known})

    def _get_index(self, digest: str) -> dict:
        index = self._call("GET", f"/api/v1/indexes/{urlparse.quote(digest, safe='')}",
                           not_found=("INDEX_NOT_FOUND", f"找不到固件索引 {digest}"))
        if not isinstance(index, dict) or not isinstance(index.get("variables"), list):
            raise ToolError("GATEWAY_PROTOCOL_ERROR", "网关索引返回格式不符合预期")
        return index

    def _workspace(self, snapshot: dict, device: dict, action: str, **fields: Any) -> Any:
        body = {
            "workspace_id": "default",
            "action": action,
            "device_id": device.get("device_id"),
            "session_id": device.get("session_id"),
            "client_id": self.client_id,
            "request_id": _request_id(),
            "base_revision": snapshot.get("revision", 0),
        }
        if device.get("edge_revision") is not None:
            body["edge_revision"] = device["edge_revision"]
        body.update(fields)
        try:
            return self.client.request("POST", "/api/v1/workspace", body=body)
        except GatewayTransportError as exc:
            raise ToolError("GATEWAY_UNAVAILABLE", f"无法连接网关：{exc}",
                            details={"route": "/api/v1/workspace", "action": action}) from None
        except GatewayHttpError as exc:
            raise self._workspace_error(exc, action) from None

    @staticmethod
    def _workspace_error(exc: GatewayHttpError, action: str) -> ToolError:
        detail = str(exc.detail or "")
        details = {"status": exc.status, "route": "/api/v1/workspace", "action": action,
                   "gateway_detail": detail}
        if exc.status == 403:
            return ToolError("GATEWAY_FORBIDDEN",
                             f"网关拒绝工作区操作（HTTP 403）：{detail or '无编辑权限'}",
                             details=details)
        if exc.status == 409:
            if "控制权" in detail:
                code = "CONTROL_UNAVAILABLE" if "持有" in detail else "CONTROL_LOST"
                return ToolError(code, f"控制权校验失败：{detail}", details=details)
            if "会话" in detail or "目标已切换" in detail:
                return ToolError("SESSION_MISMATCH", f"设备会话或目标已切换：{detail}",
                                 details=details)
            if "变量已有更新" in detail:
                return ToolError("WRITE_VERSION_CONFLICT", f"变量写入版本冲突：{detail}",
                                 details=details)
            if "版本" in detail:
                return ToolError("REVISION_CONFLICT", f"工作区版本已更新：{detail}",
                                 details=details)
            if "活动固件" in detail or "设备选择" in detail:
                return ToolError("INDEX_MISMATCH", f"设备选择或活动索引已变更：{detail}",
                                 details=details)
            return ToolError("GATEWAY_CONFLICT", f"网关拒绝操作（冲突）：{detail}",
                             details=details)
        if exc.status == 422:
            code = "GATEWAY_REJECTED"
            if "离线" in detail and "会话" not in detail:
                code = "DEVICE_OFFLINE"
            elif "会话" in detail:
                code = "SESSION_MISMATCH"
            elif "控制权" in detail:
                code = "CONTROL_LOST"
            elif "变量已有更新" in detail:
                code = "WRITE_VERSION_CONFLICT"
            elif "采样周期" in detail or "周期" in detail:
                code = "PERIOD_INVALID"
            elif "标量" in detail:
                code = "VARIABLE_NOT_FOUND"
            elif "临时监看会话已满" in detail:
                code = "SUBSCRIPTION_LIMIT"
            return ToolError(code, f"网关拒绝操作：{detail}", details=details)
        if exc.status == 404:
            return ToolError("DEVICE_NOT_FOUND", f"网关找不到设备：{detail}", details=details)
        if exc.status and exc.status >= 500:
            return ToolError("GATEWAY_ERROR", f"网关内部错误（HTTP {exc.status}）：{detail}",
                             details=details)
        return ToolError("GATEWAY_HTTP_ERROR", f"网关返回 HTTP {exc.status}：{detail}",
                         details=details)

    @staticmethod
    def _write_status(snapshot: dict) -> dict:
        selected = snapshot.get("selected")
        device = next((d for d in snapshot.get("devices", []) if d.get("device_id") == selected), {})
        digest = device.get("active_index")
        allowed = snapshot.get("mcp_allowed", {}).get(selected, {}).get(digest, {})
        keys = sorted(k for k, v in allowed.items() if v is True)
        return {"enabled": bool(keys), "device_id": selected, "index_digest": digest,
                "variables": keys, "reason": "已在工作台勾选" if keys else "默认关闭，请在工作台勾选允许 MCP 修改"}

    def status(self, **_: Any) -> dict:
        info: dict[str, Any] = {
            "ok": True,
            "mcp": {
                "server": SERVER_NAME,
                "version": __version__,
                "client_id": self.client_id,
                "temporary_ttl_ms": TEMPORARY_TTL_MS,
                "limits": {
                    "subscription_variables": MAX_SUBSCRIPTION_VARIABLES,
                    "active_subscription_variables": MAX_ACTIVE_SUBSCRIPTION_VARIABLES,
                    "active_devices": MAX_ACTIVE_DEVICES,
                    "log_sites": MAX_LOG_SITES,
                    "write_items": MAX_WRITE_ITEMS,
                    "read_keys": MAX_READ_KEYS,
                    "search_limit": MAX_SEARCH_LIMIT,
                },
                "history_routes": dict(self.history_routes),
            },
            "connected": False,
            "gateway": None,
            "write": self._write_status({}),
        }
        try:
            health = self._call("GET", "/api/v1/health")
        except ToolError as exc:
            info["gateway_error"] = exc.as_dict()["error"]
            return info
        if isinstance(health, dict):
            info["connected"] = True
            if "workbench" in (health.get("capabilities") or []):
                try:
                    info["write"] = self._write_status(self._snapshot())
                except ToolError as exc:
                    info["write"]["reason"] = exc.message
            info["gateway"] = {
                "service": health.get("service"),
                "api_version": health.get("api_version"),
                "version": health.get("version"),
                "mode": health.get("mode"),
                "instance_id": health.get("instance_id"),
                "demo": health.get("demo"),
                "capabilities": health.get("capabilities"),
            }
        else:
            info["gateway_error"] = {"code": "GATEWAY_PROTOCOL_ERROR",
                                     "message": "/api/v1/health 返回格式不符合预期"}
        return info

    def list_devices(self, **_: Any) -> dict:
        snapshot = self._snapshot()
        health = self._call("GET", "/api/v1/health")
        selected = snapshot.get("selected")
        devices = []
        for device in snapshot["devices"]:
            if not isinstance(device, dict):
                continue
            lease = device.get("lease")
            devices.append({
                "device_id": device.get("device_id"),
                "name": device.get("name"),
                "online": bool(device.get("online")),
                "selected": device.get("device_id") == selected,
                "session_id": device.get("session_id"),
                "build_id": device.get("build_id"),
                "active_index": device.get("active_index"),
                "transport": device.get("transport"),
                "source_transport": device.get("source_transport", device.get("transport")),
                "link_budget": device.get("link_budget"),
                "link_stats": device.get("link_stats"),
                "simulated": device.get("simulated"),
                "protocol": device.get("protocol"),
                "min_period": device.get("min_period"),
                "slots": device.get("slots"),
                "sample_state": device.get("sample_state"),
                "last_sample_age_ms": device.get("last_sample_age_ms"),
                "last_error": device.get("last_error") or "",
                "control_holder": lease.get("holder") if isinstance(lease, dict) else None,
                "control_until": lease.get("until") if isinstance(lease, dict) else None,
            })
        mode = health.get("mode") if isinstance(health, dict) else None
        return {
            "ok": True,
            "gateway": {
                "mode": mode,
                "version": health.get("version") if isinstance(health, dict) else None,
                "instance_id": health.get("instance_id") if isinstance(health, dict) else None,
                "selected": selected,
                "workspace_revision": snapshot.get("revision"),
            },
            "devices": devices,
            "write_authorization_configured": self._write_status(snapshot)["enabled"],
            "hint": (
                "在工作台勾选允许 MCP 修改的变量。仅可写当前设备。 "
                "Edge/远端写入需要本车控制权空闲。"),
        }

    # -- variable search / read -------------------------------------------

    def search_variables(self, query: str | None = None, name: str | None = None,
                         file: str | None = None, type: str | None = None,
                         encoding: str | None = None, device_id: str | None = None,
                         index_digest: str | None = None, writable: bool | None = None,
                         readable: bool | None = None, limit: int | None = None,
                         offset: int | None = None, **_: Any) -> dict:
        query = _optional_str(query, "query", max_length=200)
        name = _optional_str(name, "name", max_length=200)
        file = _optional_str(file, "file", max_length=400)
        type_ = _optional_str(type, "type", max_length=200)
        encoding = _optional_str(encoding, "encoding", max_length=64)
        device_id = _optional_str(device_id, "device_id", max_length=200)
        index_digest = _optional_str(index_digest, "index_digest", max_length=200)
        writable = _optional_bool(writable, "writable")
        readable = _optional_bool(readable, "readable")
        limit = _optional_int(limit, "limit", minimum=1, maximum=MAX_SEARCH_LIMIT,
                              default=DEFAULT_SEARCH_LIMIT)
        offset = _optional_int(offset, "offset", minimum=0, maximum=10_000_000, default=0)

        indexes: list[tuple[dict, dict | None, str | None]] = []
        # tuple: (index body, index list row or None, device_id or None)
        if device_id is not None:
            snapshot = self._snapshot()
            device = self._find_device(snapshot, device_id)
            active = device.get("active_index")
            if not active:
                raise ToolError("NO_ACTIVE_INDEX",
                                f"设备 {device_id} 尚未绑定活动固件索引；请先在网关/VS Code 中绑定匹配索引",
                                details={"device_id": device_id, "build_id": device.get("build_id")})
            if index_digest is not None and index_digest != active:
                raise ToolError("INDEX_MISMATCH",
                                "index_digest 与设备活动索引不一致",
                                details={"device_id": device_id, "active_index": active,
                                         "requested_index": index_digest})
            indexes.append((self._get_index(active), None, device_id))
        elif index_digest is not None:
            indexes.append((self._get_index(index_digest), None, None))
        else:
            rows = self._call("GET", "/api/v1/indexes")
            if not isinstance(rows, list):
                raise ToolError("GATEWAY_PROTOCOL_ERROR", "/api/v1/indexes 返回格式不符合预期")
            for row in rows[:8]:
                if isinstance(row, dict) and isinstance(row.get("digest"), str):
                    indexes.append((self._get_index(row["digest"]), row, None))

        folded_file = file.replace("\\", "/").casefold() if file is not None else None

        def matches(item: dict) -> bool:
            if not isinstance(item, dict):
                return False
            key = str(item.get("key") or "")
            vname = str(item.get("name") or "")
            vfile = str(item.get("file") or "").replace("\\", "/")
            vtype = str(item.get("type_name") or "")
            venc = str(item.get("encoding") or "")
            haystack = "\n".join((key, vname, vfile, vtype)).casefold()
            if query is not None and query.casefold() not in haystack:
                return False
            if name is not None and name.casefold() not in (key + "\n" + vname).casefold():
                return False
            if folded_file is not None and folded_file not in vfile.casefold():
                return False
            if type_ is not None and type_.casefold() not in (vtype + "\n" + venc).casefold():
                return False
            if encoding is not None and venc.casefold() != encoding.casefold():
                return False
            if writable is not None and bool(item.get("writable")) != writable:
                return False
            if readable is not None and bool(item.get("readable")) != readable:
                return False
            return True

        matched: list[dict] = []
        total = 0
        scanned_info = []
        for index, row, owner in indexes:
            digest = index.get("digest")
            scanned_info.append({
                "index_digest": digest,
                "build_id": index.get("build_id"),
                "source": (row or {}).get("source"),
                "device_id": owner,
            })
            for raw in index.get("variables", []):
                if not matches(raw):
                    continue
                if offset <= total < offset + limit:
                    matched.append({
                        "index_digest": digest,
                        "build_id": index.get("build_id"),
                        "device_id": owner,
                        "key": raw.get("key"),
                        "name": raw.get("name"),
                        "file": raw.get("file"),
                        "line": raw.get("line"),
                        "unit": raw.get("unit"),
                        "scope": raw.get("scope"),
                        "type_name": raw.get("type_name"),
                        "encoding": raw.get("encoding"),
                        "size": raw.get("size"),
                        "address": raw.get("address"),
                        "section": raw.get("section"),
                        "writable": bool(raw.get("writable")),
                        "readable": bool(raw.get("readable")),
                    })
                total += 1
        if not indexes:
            hint = "网关尚无已导入的固件索引；请先在网关/VS Code 中导入 AXF 或绑定索引"
        else:
            hint = None
        result = {
            "ok": True,
            "query": {"query": query, "name": name, "file": file, "type": type_,
                      "encoding": encoding, "device_id": device_id,
                      "index_digest": index_digest, "writable": writable,
                      "readable": readable, "limit": limit, "offset": offset},
            "indexes": scanned_info,
            "total": total,
            "offset": offset,
            "limit": limit,
            "has_more": offset + len(matched) < total,
            "variables": matched,
        }
        if hint:
            result["hint"] = hint
        return result

    def read_values(self, device_id: str | None = None, keys: list | None = None,
                    **_: Any) -> dict:
        device_id = _optional_str(device_id, "device_id", max_length=200)
        if keys is not None:
            keys = _require_list(keys, "keys", minimum=1, maximum=MAX_READ_KEYS)
            if any(not isinstance(key, str) or not key or len(key) > 200 for key in keys):
                raise _invalid("keys 必须是非空字符串数组")
            if len(set(keys)) != len(keys):
                raise _invalid("keys 不能重复")
        snapshot = self._snapshot()
        latest = self._call("GET", "/api/v1/latest")
        if not isinstance(latest, dict):
            raise ToolError("GATEWAY_PROTOCOL_ERROR", "/api/v1/latest 返回格式不符合预期")
        if device_id is not None:
            targets = [self._find_device(snapshot, device_id)]
            if not targets[0].get("online"):
                raise ToolError("DEVICE_OFFLINE", f"设备 {device_id} 当前离线",
                                details={"device_id": device_id})
        else:
            targets = [device for device in snapshot["devices"]
                       if isinstance(device, dict) and device.get("online")]
            if not targets:
                raise ToolError("DEVICE_OFFLINE", "当前没有在线设备")
        selected = snapshot.get("selected")
        results = []
        for device in targets:
            key = device.get("device_id")
            entry = latest.get(key)
            values = entry.get("values") if isinstance(entry, dict) else None
            if not isinstance(values, dict):
                values = {}
            session_id = entry.get("session_id") if isinstance(entry, dict) else None
            picked = ({item: values[item] for item in keys if item in values}
                      if keys is not None else dict(values))
            missing = [item for item in (keys or []) if item not in values]
            per_key_all = entry.get("per_key") if isinstance(entry, dict) else None
            per_key = {}
            for item in picked:
                meta = per_key_all.get(item) if isinstance(per_key_all, dict) else None
                per_key[item] = (dict(meta) if isinstance(meta, dict) else
                                 {"sampled_at_ms": None, "age_ms": None,
                                  "sequence": None, "source_us": None,
                                  "generation": None, "session_id": None})
            age = device.get("last_sample_age_ms")
            sample_state = device.get("sample_state")
            results.append({
                "device_id": key,
                "name": device.get("name"),
                "selected": key == selected,
                "online": bool(device.get("online")),
                "session_id": device.get("session_id"),
                "latest_session_id": session_id,
                "session_matches": session_id is None or session_id == device.get("session_id"),
                "build_id": device.get("build_id"),
                "index_digest": device.get("active_index"),
                "sample_state": sample_state,
                "last_sample_age_ms": age,
                "stale": bool(picked) and sample_state != "fresh",
                "sampled_at_ms": entry.get("sampled_at_ms") if isinstance(entry, dict) else None,
                "age_ms": entry.get("age_ms") if isinstance(entry, dict) else None,
                "latest_generation": entry.get("generation") if isinstance(entry, dict) else None,
                "per_key": per_key,
                "values": picked,
                "missing": missing,
                "value_count": len(picked),
            })
        return {
            "ok": True,
            "devices": results,
            "requested_keys": keys,
            "stale_after_ms": 2000,
            "hint": (
                "值来自 /api/v1/latest 最近采样缓存；只有当前被方案/临时/录制/VOFA 或 MCP 订阅"
                "采样的变量才会出现。未采样或 missing 的变量可先用 smartcar_subscribe 限时订阅，"
                "等 ~1 个周期后再读取。stale=true 时不应当作最新值使用。"
                "per_key[key] 给出该变量自己的 sampled_at_ms/age_ms/sequence/generation；"
                "设备级 sample_state 为 fresh 不代表每个 key 都新鲜。"),
        }

    # -- LOG query ---------------------------------------------------------

    @staticmethod
    def _logs_http_error(exc: GatewayHttpError, *, route: str, action: str) -> ToolError:
        detail = str(exc.detail or "")
        details = {"status": exc.status, "route": route, "action": action,
                   "gateway_detail": detail}
        if exc.status in (401, 403):
            return ToolError("GATEWAY_FORBIDDEN",
                             f"网关拒绝 LOG 请求（HTTP {exc.status}）：{detail or '检查权限'}",
                             details=details)
        if exc.status == 404:
            if "设备" in detail:
                return ToolError("DEVICE_NOT_FOUND", f"找不到设备：{detail}", details=details)
            return ToolError("LOGS_UNAVAILABLE",
                             "网关未启用 LOG 服务或 /api/v1/logs 路由不存在"
                             "（SMARTCAR_LOGS=0 或网关版本较旧）", details=details)
        if exc.status == 409:
            if "远端日志网关不可达" in detail:
                return ToolError("GATEWAY_UNAVAILABLE", f"远端日志网关暂时不可达：{detail}",
                                 details=details)
            if "会话" in detail:
                return ToolError("SESSION_MISMATCH", f"设备会话已切换：{detail}", details=details)
            if "离线" in detail or "不支持" in detail:
                return ToolError("LOG_UNAVAILABLE",
                                 f"设备离线、会话已过期或固件/目录不支持 LOG：{detail}",
                                 details=details)
            if "目录" in detail or "验证" in detail:
                return ToolError("LOG_CATALOG_UNAVAILABLE", f"LOG 目录不可用：{detail}",
                                 details=details)
            if "订阅点" in detail:
                return ToolError("LOG_SITE_INVALID", f"LOG 调用点无效：{detail}", details=details)
            if "48" in detail or "超过" in detail:
                return ToolError("LOG_LIMIT", f"LOG 订阅超过上限：{detail}", details=details)
            if "会话已满" in detail:
                return ToolError("SUBSCRIPTION_LIMIT", f"LOG 临时订阅会话已满：{detail}",
                                 details=details)
            if "间隔" in detail or "优先级" in detail:
                return ToolError("INVALID_ARGUMENT", f"LOG 订阅参数无效：{detail}", details=details)
            return ToolError("LOG_REJECTED", f"网关拒绝 LOG 操作：{detail}", details=details)
        if exc.status == 422:
            return ToolError("LOG_REJECTED", f"网关拒绝 LOG 请求：{detail}", details=details)
        if exc.status and exc.status >= 500:
            return ToolError("GATEWAY_ERROR", f"网关内部错误（HTTP {exc.status}）：{detail}",
                             details=details)
        return ToolError("GATEWAY_HTTP_ERROR", f"网关返回 HTTP {exc.status}：{detail}",
                         details=details)

    def _get_logs(self, device_id: str) -> dict:
        try:
            view = self.client.request(
                "GET", "/api/v1/logs",
                params={"device_id": device_id, "client_id": self.client_id})
        except GatewayTransportError as exc:
            raise ToolError("GATEWAY_UNAVAILABLE", f"无法连接网关：{exc}",
                            details={"route": "/api/v1/logs"}) from None
        except GatewayHttpError as exc:
            raise self._logs_http_error(exc, route="/api/v1/logs", action="view") from None
        if not isinstance(view, dict):
            raise ToolError("GATEWAY_PROTOCOL_ERROR", "/api/v1/logs 返回格式不符合预期")
        return view

    def _post_logs(self, device_id: str, body: dict, action: str) -> dict:
        payload = {"device_id": device_id, "client_id": self.client_id, **body}
        try:
            view = self.client.request("POST", "/api/v1/logs", body=payload)
        except GatewayTransportError as exc:
            raise ToolError("GATEWAY_UNAVAILABLE", f"无法连接网关：{exc}",
                            details={"route": "/api/v1/logs", "action": action}) from None
        except GatewayHttpError as exc:
            raise self._logs_http_error(exc, route="/api/v1/logs", action=action) from None
        if not isinstance(view, dict):
            raise ToolError("GATEWAY_PROTOCOL_ERROR", "/api/v1/logs 返回格式不符合预期")
        return view

    @staticmethod
    def _site_view(site: Any) -> dict | None:
        if not isinstance(site, dict) or type(site.get("id")) is not int:
            return None
        key = site.get("key")
        if not isinstance(key, str):
            file_key, line = site.get("file_key"), site.get("line")
            key = f"{file_key}:{line}" if file_key is not None and line is not None else None
        return {"id": site["id"], "key": key, "source": site.get("source"),
                "line": site.get("line"), "format": site.get("format")}

    def _group_view(self, snapshot: dict, device_id: str) -> dict:
        device = self._find_device(snapshot, device_id)
        plans = (snapshot.get("device_schemes") or {}).get(device_id) or {}
        groups = plans.get("groups")
        context = {"device_id": device_id, "session_id": device.get("session_id"),
                   "index_digest": device.get("active_index"),
                   "scheme_id": plans.get("active_id"), "groups_revision": plans.get("groups_revision")}
        # manual_watch and the independent LOG switches shipped together. A legacy
        # gateway silently drops unknown fields on a full groups_apply request.
        supported = (isinstance(groups, list) and "manual_watch" in plans
                     and type(context["groups_revision"]) is int
                     and all(all(type(g.get(k)) is bool for k in
                                 ("enabled", "default_enabled", "log_enabled", "default_log_enabled"))
                             for g in groups))
        return {"ok": True, "device_id": device_id, "online": bool(device.get("online")),
                "build_id": device.get("build_id"), "scheme": plans.get("active"),
                "schemes": plans.get("names", []), "context": context,
                "groups": groups or [], "manual_watch": plans.get("manual_watch", {}),
                "unmatched": plans.get("unmatched", {}), "independent_switches": supported}

    def list_groups(self, device_id: str) -> dict:
        return self._group_view(self._snapshot(), _require_str(device_id, "device_id", max_length=200))

    def create_group(self, device_id: str, context: dict, **fields: Any) -> dict:
        return self._edit_group(device_id, context, "create", None, fields)

    def update_group(self, device_id: str, context: dict, group_id: str | list[str], **fields: Any) -> dict:
        if not fields:
            raise _invalid("未指定分组修改内容")
        return self._edit_group(device_id, context, "update", group_id, fields)

    def delete_group(self, device_id: str, context: dict, group_id: str) -> dict:
        return self._edit_group(device_id, context, "delete", group_id, {})

    def _edit_group(self, device_id, context, action, group_id, fields):
        device_id = _require_str(device_id, "device_id", max_length=200)
        snapshot = self._snapshot()
        device = self._find_device(snapshot, device_id)
        view = self._group_view(snapshot, device_id)
        if not view["online"]:
            raise ToolError("DEVICE_OFFLINE", "设备已离线")
        if not view["scheme"] or not view["context"]["scheme_id"]:
            raise ToolError("NO_ACTIVE_SCHEME", "请先在工作台创建或选择方案")
        if not view["independent_switches"] or not view["build_id"] or (
                device.get("source") == "remote" and type(device.get("edge_revision")) is not int):
            raise ToolError("GROUPS_UNAVAILABLE", "请核对固件及网关是否支持变量和日志独立开关")
        if not isinstance(context, dict) or type(context.get("groups_revision")) is not int:
            raise _invalid("请提供 smartcar_list_groups 返回的 context")
        if context != view["context"]:
            raise ToolError("REVISION_CONFLICT", "设备、固件、方案或分组已变化，请重新查询分组")

        groups = list(view["groups"])
        if action == "create":
            group_id = _new_id("grp_")
            group = dict(id=group_id, enabled=False, default_enabled=False, log_enabled=False,
                         default_log_enabled=False, variables={}, log_sites=[], log_period_ms=100,
                         log_alarm=False, build_id=view["build_id"])
            position = len(groups)
        elif action == "update" and isinstance(group_id, list):
            if fields.keys() - {"variables", "remove_variables", "add_log_sites", "remove_log_sites"}:
                raise _invalid("多选仅支持增删成员")
            ids = {_require_str(v, "group_id", max_length=80)
                   for v in _require_list(group_id, "group_id", minimum=1, maximum=32)}
            if len(ids) != len(group_id):
                raise _invalid("分组 ID 重复")
            if ids - {g["id"] for g in groups}:
                raise ToolError("GROUP_NOT_FOUND", "分组已变化，请重新查询")
            for i, original in enumerate(groups):
                if original["id"] in ids:
                    group = dict(original)
                    self._edit_members(device, group, fields)
                    for key in fields.get("variables", {}):
                        if key in original["variables"]:
                            group["variables"][key] = original["variables"][key]
                    groups[i] = group
        else:
            group_id = _require_str(group_id, "group_id", max_length=80)
            position = next((i for i, g in enumerate(groups) if g["id"] == group_id), None)
            if position is None:
                raise ToolError("GROUP_NOT_FOUND", "当前设备和方案中没有该分组")
            group = dict(groups.pop(position))

        if action != "delete" and not isinstance(group_id, list):
            if "name" in fields:
                group["name"] = _require_str(fields["name"], "name", max_length=64).strip()
                if any(g["name"] == group["name"] for g in groups):
                    raise _invalid("分组名称重复")
            for key in ("enabled", "default_enabled", "log_enabled", "default_log_enabled", "log_alarm"):
                if key in fields:
                    if type(fields[key]) is not bool:
                        raise _invalid(f"{key} 必须是布尔值")
                    group[key] = fields[key]
            if "log_period_ms" in fields:
                group["log_period_ms"] = _require_int(fields["log_period_ms"], "log_period_ms",
                                                      minimum=1, maximum=65535)
            self._edit_members(device, group, fields)
            position = _require_int(fields.get("order", position), "order", minimum=0, maximum=len(groups))
            groups.insert(position, group)

        # The gateway replaces one build's group list atomically. Preserve the
        # other groups and pin Host, Edge and group revisions to the same read.
        result = self._workspace(snapshot, device, "groups_apply", scheme_id=context["scheme_id"],
                                 build_id=view["build_id"], base_groups_revision=context["groups_revision"],
                                 groups=[dict(g, order=i) for i, g in enumerate(groups)])
        if not isinstance(result, dict) or result.get("type") != "snapshot":
            raise ToolError("GATEWAY_PROTOCOL_ERROR", "未收到分组快照，请重新查询后核对")
        updated = self._group_view(result, device_id)
        if updated["context"] != dict(context, groups_revision=context["groups_revision"] + 1):
            raise ToolError("REVISION_CONFLICT", "操作后分组状态已变化，请重新查询核对，不要自动重试")
        return dict(updated, action=action, group_id=group_id)

    def _edit_members(self, device, group, fields):
        def keys(field, limit):
            values = _require_list(fields.get(field, []), field, maximum=limit)
            return list(dict.fromkeys(_require_str(v, field, max_length=80) for v in values))

        variables = dict(group["variables"])
        additions = fields.get("variables", {})
        if not isinstance(additions, dict) or len(additions) > 32 or ("variables" in fields and not additions):
            raise _invalid("variables 应为 1–32 个变量 key 到周期的映射")
        for key in keys("remove_variables", 32):
            if key in additions or key not in variables:
                raise _invalid(f"变量不在组内或同时要求添加和删除：{key}")
            del variables[key]
        if additions:
            if not device.get("active_index"):
                raise ToolError("NO_ACTIVE_INDEX", "请先绑定固件索引")
            index = self._get_index(device["active_index"])
            metas = {v["key"]: v for v in index["variables"]}
            for key, ms in additions.items():
                _require_str(key, "variable key", max_length=80)
                if key not in metas:
                    raise ToolError("VARIABLE_NOT_FOUND", f"当前索引中没有变量 {key}")
                if not metas[key].get("readable"):
                    raise ToolError("VARIABLE_NOT_READABLE", f"变量 {key} 不可读")
                variables[key] = _require_int(ms, key, minimum=device.get("min_period") or 1, maximum=65535)

        sites = list(group["log_sites"])
        add_sites = keys("add_log_sites", 48)
        for key in keys("remove_log_sites", 48):
            if key in add_sites or key not in sites:
                raise _invalid(f"日志不在组内或同时要求添加和删除：{key}")
            sites.remove(key)
        if add_sites:
            logs = self._get_logs(device["device_id"])
            if logs.get("session_id") != device["session_id"] or logs.get("build_id") != device["build_id"]:
                raise ToolError("SESSION_MISMATCH", "日志目录的会话或固件已切换")
            known = {s["key"] for raw in logs.get("sites", []) if (s := self._site_view(raw))}
            for key in add_sites:
                if key not in known:
                    raise ToolError("LOG_SITE_NOT_FOUND", f"当前日志目录中没有调用点 {key}")
                if key not in sites:
                    sites.append(key)
        if len(variables) > 32 or len(sites) > 48:
            raise _invalid("单组最多 32 个变量和 48 个日志调用点")
        group.update(variables=variables, log_sites=sites)

    def _selected_device(self, snapshot: dict, device_id: str | None = None, *,
                         require_online: bool = False) -> dict:
        device_id = device_id or snapshot.get("selected")
        if not device_id:
            raise ToolError("DEVICE_NOT_SELECTED", "当前没有选中设备")
        device = self._find_device(snapshot, device_id)
        if require_online and not device.get("online"):
            raise ToolError("DEVICE_OFFLINE", f"设备 {device_id} 离线")
        return device

    @staticmethod
    def _require_selected(snapshot: dict, device: dict) -> None:
        if snapshot.get("selected") != device.get("device_id"):
            raise ToolError("DEVICE_NOT_SELECTED", "请先在工作台选择目标设备")

    def _allowed_keys(self, snapshot: dict, device: dict) -> list[str]:
        digest = device.get("active_index")
        allowed = snapshot.get("mcp_allowed", {}).get(device.get("device_id"), {}).get(digest, {})
        return sorted(key for key, value in allowed.items() if value is True)

    def _annotation_request(self, method: str, route: str, *, params=None, body=None) -> Any:
        try:
            return self.client.request(method, route, params=params, body=body)
        except GatewayTransportError as exc:
            raise ToolError("GATEWAY_UNAVAILABLE", f"无法连接网关：{exc}",
                            details={"route": route}) from None
        except GatewayHttpError as exc:
            details = {"status": exc.status, "route": route, "gateway_detail": exc.detail}
            payload = exc.payload if isinstance(exc.payload, dict) else {}
            for name in ("code", "existing"):
                if name in payload:
                    details[name] = payload[name]
            if exc.status == 404:
                code = "ANNOTATION_NOT_FOUND"
            elif exc.status == 409:
                code = "ANNOTATION_CONFLICT"
            elif exc.status in (400, 422):
                code = "ANNOTATION_INVALID"
            elif exc.status in (401, 403):
                code = "GATEWAY_FORBIDDEN"
            else:
                code = "ANNOTATION_FAILED"
            raise ToolError(code, exc.detail or f"标注请求失败（HTTP {exc.status}）",
                            details=details) from None

    def set_write_permissions(self, device_id: str, keys: list, allowed: bool,
                              session_id: str | None = None,
                              index_digest: str | None = None, **_: Any) -> dict:
        device_id = _require_str(device_id, "device_id", max_length=200)
        if type(allowed) is not bool:
            raise _invalid("allowed 必须是布尔值")
        keys = _require_list(keys, "keys", minimum=1, maximum=64)
        keys = list(dict.fromkeys(_require_str(key, "key", max_length=200) for key in keys))
        session_id = _optional_str(session_id, "session_id", max_length=200)
        index_digest = _optional_str(index_digest, "index_digest", max_length=200)
        snapshot = self._snapshot()
        device = self._find_device(snapshot, device_id)
        self._require_selected(snapshot, device)
        if not device.get("session_id") or session_id and session_id != device["session_id"]:
            raise ToolError("SESSION_MISMATCH", "设备会话已切换")
        digest = device.get("active_index")
        if not digest or index_digest and index_digest != digest:
            raise ToolError("INDEX_MISMATCH", "请核对活动索引")
        index = self._get_index(digest)
        metas = {item["key"]: item for item in index["variables"]}
        for key in keys:
            if key not in metas or not metas[key].get("writable"):
                raise ToolError("VARIABLE_NOT_WRITABLE", f"{key} 不可写")
        for key in keys:
            result = self._workspace(snapshot, device, "mcp_permission",
                                     key=key, index=digest, allowed=allowed)
            if isinstance(result, dict) and isinstance(result.get("devices"), list):
                snapshot = result
            else:
                snapshot = self._snapshot()
        return {"ok": True, "device_id": device_id, "index_digest": digest,
                "keys": keys, "allowed": allowed, "write": self._write_status(snapshot)}

    def manage_flash(self, action: str = "list", device_id: str | None = None,
                     session_id: str | None = None, index_digest: str | None = None,
                     key: str | None = None, expected_hex: str | None = None,
                     **_: Any) -> dict:
        action = _require_str(action, "action", max_length=32)
        if action not in {"list", "remove"}:
            raise _invalid("action 必须是 list 或 remove")
        snapshot = self._snapshot()
        device = self._selected_device(snapshot, device_id, require_online=action == "remove")
        if action == "list":
            data = self._call("GET", "/api/v1/flash",
                              params={"device_id": device["device_id"]})
            return {"ok": True, "device_id": device["device_id"], "flash": data}
        if not device.get("online"):
            raise ToolError("DEVICE_OFFLINE", "设备离线")
        self._require_selected(snapshot, device)
        if not device.get("session_id") or session_id and session_id != device["session_id"]:
            raise ToolError("SESSION_MISMATCH", "设备会话已切换")
        digest = device.get("active_index")
        if not digest or index_digest and index_digest != digest:
            raise ToolError("INDEX_MISMATCH", "请核对活动索引")
        key = _require_str(key, "key", max_length=200)
        expected_hex = _require_str(expected_hex, "expected_hex", max_length=128)
        if key not in self._allowed_keys(snapshot, device):
            raise ToolError("VARIABLE_NOT_ALLOWED", "该变量未授权 MCP 写入")
        fields = {
            "key": key, "index": digest, "build_id": device.get("build_id") or "",
            "expected_hex": expected_hex,
        }
        health = self._call("GET", "/api/v1/health")
        control_id = None
        if health.get("mode") == "edge" or device.get("transport") == "remote":
            lease = self._workspace(snapshot, device, "control")
            if not isinstance(lease, dict) or not lease.get("control_id"):
                raise ToolError("CONTROL_UNAVAILABLE", "未取得车端控制权")
            control_id = lease["control_id"]
            self._control = {"device_id": device["device_id"], "control_id": control_id}
            fields["control_id"] = control_id
        try:
            fresh = self._snapshot()
            target = self._find_device(fresh, device["device_id"])
            self._require_selected(fresh, target)
            if (target.get("session_id") != device.get("session_id")
                    or target.get("active_index") != digest):
                raise ToolError("SESSION_MISMATCH", "设备会话或活动索引已切换")
            result = self._workspace(fresh, target, "flash_remove", **fields)
            if not isinstance(result, dict) or result.get("state") != "removed":
                raise ToolError("FLASH_REMOVE_UNCONFIRMED", "车端未确认移除 Flash 启动覆盖项",
                                details={"gateway": result})
            return {"ok": True, "device_id": device["device_id"], "key": key,
                    "result": result}
        finally:
            if control_id:
                try:
                    current = self._snapshot()
                    target = self._find_device(current, device["device_id"])
                    self._workspace(current, target, "release", control_id=control_id)
                except ToolError:
                    pass
                self._control = None

    def control_device(self, action: str, device_id: str | None = None,
                       session_id: str | None = None, stable_id: str | None = None,
                       port: str | None = None, baud: int | None = None,
                       transport: str | None = None,
                       endpoint: str | None = None, edge_id: str | None = None,
                       alias: str | None = None, **_: Any) -> dict:
        action = _require_str(action, "action", max_length=32)
        if action not in {"ports", "connect", "disconnect", "reconnect", "select",
                          "join_edge", "recover"}:
            raise _invalid("不支持的设备控制 action")
        if transport is not None and (action != "connect" or transport not in ("usb_cdc", "uart")):
            raise _invalid("仅 connect 可选择 usb_cdc 或 uart，SPI 由 Linux Edge 固定配置")
        if action == "ports":
            return {"ok": True, "ports": self._call("GET", "/api/v1/ports")}
        if action == "connect":
            stable_id = _require_str(stable_id, "stable_id", max_length=300)
            port = _require_str(port, "port", max_length=300)
            body = {"stable_id": stable_id, "port": port}
            if transport:
                body["transport"] = transport
            if baud is not None:
                body["baud"] = _require_int(baud, "baud", minimum=1200, maximum=4_000_000)
            if transport == "uart" and "uart" not in (self._call("GET", "/api/v1/health").get("capabilities") or []):
                raise _invalid("网关没有声明 UART 能力，请升级或核对部署配置")
            return {"ok": True, "result": self._call("POST", "/api/v1/connect", body=body)}
        if action == "join_edge":
            endpoint = _require_str(endpoint, "endpoint", max_length=300)
            body = {"endpoint": endpoint}
            if edge_id is not None:
                body["edge_id"] = _require_str(edge_id, "edge_id", max_length=255)
            if alias is not None:
                body["alias"] = _require_str(alias, "alias", max_length=255)
            return {"ok": True, "result": self._call("POST", "/api/v1/edges", body=body)}
        snapshot = self._snapshot()
        device = self._selected_device(snapshot, device_id)
        session_id = _optional_str(session_id, "session_id", max_length=200)
        if session_id and session_id != device.get("session_id"):
            raise ToolError("SESSION_MISMATCH", "设备会话已切换")
        if action == "select":
            return {"ok": True, "result": self._workspace(snapshot, device, "select")}
        if action == "disconnect":
            return {"ok": True, "result": self._workspace(snapshot, device, "disconnect")}
        if action == "reconnect":
            body = {"session_id": session_id or device.get("session_id") or ""}
            route = "/api/v1/devices/" + urlparse.quote(device["device_id"], safe="") + "/reconnect"
            return {"ok": True, "result": self._call("POST", route, body=body)}
        if action == "recover":
            body = {}
            if device.get("device_id"):
                body = {"device_id": device["device_id"],
                        "session_id": session_id or device.get("session_id") or ""}
            return {"ok": True, "result": self._call("POST", "/api/v1/managed/recover", body=body)}
        raise _invalid("不支持的设备控制 action")

    def manage_firmware(self, action: str, path: str | None = None,
                        index_digest: str | None = None, device_id: str | None = None,
                        session_id: str | None = None, **_: Any) -> dict:
        action = _require_str(action, "action", max_length=32)
        if action not in {"list", "import_elf", "bind", "sync_edge"}:
            raise _invalid("action 必须是 list/import_elf/bind/sync_edge")
        if action == "list":
            return {"ok": True, "indexes": self._call("GET", "/api/v1/indexes")}
        if action == "import_elf":
            source = Path(_require_str(path, "path", max_length=4096)).expanduser()
            if not source.is_file():
                raise ToolError("FILE_NOT_FOUND", f"找不到 ELF/AXF 文件：{source}")
            if source.stat().st_size > MAX_ARTIFACT:
                raise ToolError("FILE_TOO_LARGE", f"ELF/AXF 超过 {MAX_ARTIFACT} 字节")
            index = self._call("POST", "/api/v1/indexes/elf", body=source.read_bytes())
            if not isinstance(index, dict) or not index.get("digest"):
                raise ToolError("GATEWAY_PROTOCOL_ERROR", "网关未返回有效索引")
            return {
                "ok": True,
                "index": {key: index.get(key) for key in
                          ("digest", "build_id", "artifact", "arch", "bits", "endian")},
                "variables": len(index.get("variables") or []),
            }
        index_digest = _require_str(index_digest, "index_digest", max_length=128)
        snapshot = self._snapshot()
        device = self._selected_device(snapshot, device_id, require_online=True)
        session_id = _optional_str(session_id, "session_id", max_length=200)
        if session_id and session_id != device.get("session_id"):
            raise ToolError("SESSION_MISMATCH", "设备会话已切换")
        if device.get("source_transport", device.get("transport")) == "local_socket":
            raise _invalid("同机 Linux 车控使用自动注册的变量，不能绑定或同步固件索引")
        if action == "bind":
            result = self._workspace(snapshot, device, "bind", index=index_digest)
            return {"ok": True, "action": action, "result": result}
        if device.get("source") != "remote" and device.get("transport") != "remote":
            raise _invalid("sync_edge 只能用于当前选中且在线的远程 MCU")
        self._require_selected(snapshot, device)
        if not device.get("session_id"):
            raise ToolError("SESSION_MISMATCH", "远端设备会话尚未建立")
        index = self._get_index(index_digest)
        result = self._call(
            "POST", "/api/v1/indexes/edge/import",
            params={"device_id": device["device_id"], "session_id": device["session_id"]},
            body=index,
        )
        if not isinstance(result, dict) or result.get("digest") != index_digest:
            raise ToolError("REMOTE_INDEX_MISMATCH", "香橙派返回的索引 digest 不一致")
        return {"ok": True, "action": action, "device_id": device["device_id"],
                "index_digest": index_digest, "variables": len(result.get("variables") or [])}

    def manage_scheme(self, action: str, name: str | None = None, source: str | None = None,
                      scheme_id: str | None = None, document: dict | None = None,
                      path: str | None = None, device_id: str | None = None,
                      session_id: str | None = None, key: str | None = None,
                      period: int | None = None, enabled: bool | None = None,
                      **_: Any) -> dict:
        action = _require_str(action, "action", max_length=32)
        allowed = {"list", "create", "load", "copy", "rename", "save", "delete",
                   "export", "import", "plot", "favorite"}
        if action not in allowed:
            raise _invalid("不支持的方案操作")
        snapshot = self._snapshot()
        device = self._selected_device(snapshot, device_id)
        plans = snapshot.get("device_schemes", {}).get(device["device_id"], {})
        active = plans.get("active") or snapshot.get("active_scheme")
        active_id = plans.get("active_id")
        if action == "list":
            names = list(plans.get("names") or snapshot.get("schemes", {}).keys())
            return {
                "ok": True,
                "device_id": device["device_id"],
                "active": active,
                "active_id": active_id,
                "names": names,
                "groups_revision": plans.get("groups_revision"),
                "groups": plans.get("groups") or [],
                "watch": plans.get("watch") or {},
                "plots": snapshot.get("plots", {}).get(device["device_id"], {}),
                "favorites": snapshot.get("favorites", {}).get(device["device_id"], {}),
            }
        if action == "export":
            ref = scheme_id or name or active
            if not ref:
                raise ToolError("NO_ACTIVE_SCHEME", "当前没有活动方案")
            params = {"name": ref} if not scheme_id else {"scheme_id": ref}
            params["device_id"] = device["device_id"]
            return {"ok": True,
                    "document": self._call("GET", "/api/v1/schemes/export", params=params)}
        if action == "import":
            doc = document
            if doc is None and path:
                file_path = Path(_require_str(path, "path", max_length=4096)).expanduser()
                if not file_path.is_file():
                    raise ToolError("FILE_NOT_FOUND", f"找不到方案文件：{file_path}")
                if file_path.stat().st_size > 1024 * 1024:
                    raise ToolError("FILE_TOO_LARGE", "方案文件超过 1 MiB")
                try:
                    doc = json.loads(file_path.read_text(encoding="utf-8-sig"))
                except (OSError, ValueError) as exc:
                    raise _invalid(f"方案文件无法解析：{exc}") from None
            if not isinstance(doc, dict):
                raise _invalid("import 需要 document 对象或 path")
            body = {"document": doc, "name": name or "", "device_id": device["device_id"],
                    "target_device_id": device["device_id"]}
            return {"ok": True,
                    "result": self._call("POST", "/api/v1/schemes/import", body=body)}
        if action in {"plot", "favorite"}:
            self._require_selected(snapshot, device)
            key = _require_str(key, "key", max_length=200)
            if action == "plot":
                if period is not None:
                    period = _require_int(period, "period", minimum=device.get("min_period") or 1,
                                          maximum=65535)
                result = self._workspace(snapshot, device, "plot", key=key, period=period)
            else:
                if enabled is not None and type(enabled) is not bool:
                    raise _invalid("enabled 必须是布尔值")
                result = self._workspace(snapshot, device, "favorite", key=key,
                                         period=True if enabled is not False else None)
            return {"ok": True, "action": action, "result": result}
        self._require_selected(snapshot, device)
        session_id = _optional_str(session_id, "session_id", max_length=200)
        if session_id and session_id != device.get("session_id"):
            raise ToolError("SESSION_MISMATCH", "设备会话已切换")
        mapping = {"create": "scheme_create", "load": "scheme_load", "copy": "scheme_copy",
                   "rename": "scheme_rename", "save": "scheme_save", "delete": "scheme_delete"}
        fields = {}
        if action in {"create", "save"}:
            fields["name"] = _require_str(name, "name", max_length=64)
        elif action == "copy":
            fields["name"] = _require_str(name, "name", max_length=64)
            fields["source"] = source or active
            if not fields["source"]:
                raise ToolError("NO_ACTIVE_SCHEME", "当前没有可复制的方案")
        elif action == "rename":
            fields["name"] = _require_str(name, "name", max_length=64)
            fields["scheme_id"] = scheme_id or source or active_id or active
            if not fields["scheme_id"]:
                raise ToolError("NO_ACTIVE_SCHEME", "找不到要重命名的方案")
        elif action in {"load", "delete"}:
            ref = scheme_id or name or active
            if not ref:
                raise ToolError("NO_ACTIVE_SCHEME", "找不到目标方案")
            fields["scheme_id"] = ref
        result = self._workspace(snapshot, device, mapping[action], **fields)
        return {"ok": True, "action": action, "result": result}

    def control_recording(self, action: str, device_id: str | None = None,
                          session_id: str | None = None,
                          recording_session_id: str | None = None,
                          name: str | None = None, size_bytes: int | None = None,
                          **_: Any) -> dict:
        action = _require_str(action, "action", max_length=32)
        if action not in {"status", "start", "stop", "remove_segment"}:
            raise _invalid("action 必须是 status/start/stop/remove_segment")
        snapshot = self._snapshot()
        device = self._selected_device(snapshot, device_id)
        recording = snapshot.get("recording") if isinstance(snapshot.get("recording"), dict) else {}
        if action == "status":
            storage = self._call("GET", "/api/v1/history/storage",
                                 params={"device_id": device["device_id"]})
            return {"ok": True, "device_id": device["device_id"], "recording": recording,
                    "storage": storage}
        session_id = _optional_str(session_id, "session_id", max_length=200)
        if session_id and session_id != device.get("session_id"):
            raise ToolError("SESSION_MISMATCH", "设备会话已切换")
        self._require_selected(snapshot, device)
        if action == "start":
            if recording.get("active") is True:
                raise ToolError("RECORDING_ACTIVE", "设备已在录制中")
            result = self._workspace(snapshot, device, "record_start")
            if not isinstance(result, dict) or result.get("active") is not True:
                raise ToolError("RECORDING_NOT_STARTED", "网关未确认录制已开始",
                                details={"gateway": result})
            return {"ok": True, "action": action, "recording": result}
        if action == "stop":
            if recording.get("active") is not True:
                raise ToolError("RECORDING_NOT_ACTIVE", "当前没有活动录制")
            current_session = recording.get("session_id")
            if recording_session_id is not None:
                expected = _require_str(recording_session_id, "recording_session_id",
                                        max_length=128)
                if expected != current_session:
                    raise ToolError("RECORDING_SESSION_MISMATCH", "录制会话已变化")
            result = self._workspace(snapshot, device, "record_stop")
            if not isinstance(result, dict) or result.get("active") is not False:
                raise ToolError("RECORDING_NOT_STOPPED", "网关未确认录制已停止",
                                details={"gateway": result})
            return {"ok": True, "action": action, "recording": result}
        name = _require_str(name, "name", max_length=256)
        size_bytes = _require_int(size_bytes, "size_bytes", minimum=0, maximum=2**63 - 1)
        result = self._call("POST", "/api/v1/history/remove-segment", body={
            "device_id": device["device_id"], "session_id": device.get("session_id"),
            "name": name, "size_bytes": size_bytes,
        })
        return {"ok": True, "action": action, "result": result}

    def manage_retention(self, action: str = "status", **fields: Any) -> dict:
        action = _require_str(action, "action", max_length=32)
        if action not in {"status", "update", "run"}:
            raise _invalid("action 必须是 status/update/run")
        if action == "status":
            return {"ok": True, "retention": self._call("GET", "/api/v1/retention")}
        if action == "run":
            return {"ok": True, "retention": self._call("POST", "/api/v1/retention/run", body={})}
        allowed = {"enabled", "interval_seconds", "keep_recent_sessions", "record_quota",
                   "min_free_bytes", "trigger_ratio", "target_ratio", "archive_required"}
        patch = {key: value for key, value in fields.items() if key in allowed and value is not None}
        if not patch:
            raise _invalid("update 至少提供一个保留策略字段")
        return {"ok": True, "retention": self._call("POST", "/api/v1/retention", body=patch)}

    def archive_history(self, destination: str, device_id: str | None = None,
                        session_ids: list | None = None, build_id: str | None = None,
                        include_samples: bool = False, include_events: bool = True,
                        include_incomplete: bool = False, include_corrupt: bool = True,
                        **_: Any) -> dict:
        destination = _require_str(destination, "destination", max_length=4096)
        session_ids = _require_list(session_ids, "session_ids", maximum=200) if session_ids is not None else None
        if session_ids is not None:
            session_ids = [_require_str(item, "session_id", max_length=128) for item in session_ids]
        build_id = _optional_str(build_id, "build_id", max_length=256)
        for name, value in (("include_samples", include_samples), ("include_events", include_events),
                            ("include_incomplete", include_incomplete),
                            ("include_corrupt", include_corrupt)):
            if type(value) is not bool:
                raise _invalid(f"{name} 必须是布尔值")
        snapshot = self._snapshot()
        device = self._selected_device(snapshot, device_id)
        health = self._call("GET", "/api/v1/health")
        options = {
            "include_samples": include_samples, "include_events": include_events,
            "include_incomplete": include_incomplete, "include_corrupt": include_corrupt,
        }
        if health.get("mode") == "host" or not getattr(self.client, "base_url", None):
            body = {"device_id": device["device_id"], "destination": destination,
                    "session_ids": session_ids, "build_id": build_id, **options}
            return self._call("POST", "/api/v1/history/archive", body=body)
        from .history_sync import HistorySync, HistorySyncError
        base_url = self.client.base_url
        try:
            archive = HistorySync(
                base_url, device_id=device["device_id"], destination=destination,
                ca_file=getattr(self.client, "ca_file", "") or None,
                token=getattr(self.client, "token", "") or None,
                allow_insecure_http=base_url.lower().startswith("http://"), **options)
            report = archive.sync(build_id=build_id, session_ids=session_ids).to_dict()
        except HistorySyncError as exc:
            raise ToolError("ARCHIVE_FAILED", str(exc)) from None
        return {"ok": bool(report.get("ok")), "device_id": device["device_id"],
                "report": report}

    def export_history(self, resource: str, path: str, filters: dict | None = None,
                       max_rows: int = 10000, **_: Any) -> dict:
        resource = _require_str(resource, "resource", max_length=32)
        if resource not in {"sessions", "segments", "samples", "events", "params", "stats"}:
            raise _invalid("resource 必须是 sessions/segments/samples/events/params/stats")
        target = Path(_require_str(path, "path", max_length=4096)).expanduser()
        max_rows = _require_int(max_rows, "max_rows", minimum=1, maximum=100000)
        if filters is None:
            filters = {}
        if not isinstance(filters, dict):
            raise _invalid("filters 必须是对象")
        page_limits = {"sessions": 200, "segments": 500, "samples": 1000,
                       "events": 1000, "params": 1000}
        rows = []
        page = _optional_int(filters.get("page"), "filters.page", minimum=1,
                             maximum=10_000_000, default=1)
        requested_size = filters.get("page_size")
        size = min(max_rows, page_limits.get(resource, 1000),
                   _optional_int(requested_size, "filters.page_size", minimum=1,
                                 maximum=1000, default=page_limits.get(resource, 1000)))
        truncated = False
        while len(rows) < max_rows:
            query = dict(filters)
            query["page"] = page
            query["page_size"] = size
            if resource == "stats":
                query.pop("page", None)
                query.pop("page_size", None)
            result = self.query_history(resource, query)
            data = result.get("data")
            if not isinstance(data, dict):
                rows.append({"value": data})
                break
            batch = None
            for name in (resource, "items", "rows", "series", "samples", "events", "params"):
                if isinstance(data.get(name), list):
                    batch = data[name]
                    break
            if batch is None:
                rows.append(data)
                break
            remaining = max_rows - len(rows)
            if len(batch) > remaining:
                rows.extend(batch[:remaining])
                truncated = True
                break
            rows.extend(batch)
            if resource == "stats" or not data.get("has_more") or not batch:
                break
            page += 1
        target.parent.mkdir(parents=True, exist_ok=True)

        def cell(value):
            if value is None:
                return ""
            if isinstance(value, (dict, list, tuple)):
                return json.dumps(value, ensure_ascii=False, separators=(",", ":"))
            return value

        fieldnames = []
        for row in rows:
            for name in (row.keys() if isinstance(row, dict) else ("value",)):
                if name not in fieldnames:
                    fieldnames.append(name)
        with target.open("w", encoding="utf-8-sig", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=fieldnames or ["value"])
            writer.writeheader()
            for row in rows:
                value = row if isinstance(row, dict) else {"value": row}
                writer.writerow({name: cell(value.get(name)) for name in fieldnames or ["value"]})
        return {"ok": True, "resource": resource, "path": str(target),
                "rows": len(rows), "truncated": truncated}

    def manage_annotation(self, action: str = "list", build_id: str | None = None,
                          var_key: str | None = None, fields: dict | None = None,
                          expected_revision: int | None = None, force: bool = False,
                          revision: int | None = None, query: str | None = None,
                          tag: str | None = None, file: str | None = None,
                          provenance: str | None = None, limit: int = 50, offset: int = 0,
                          source_text: str | None = None, var: dict | None = None,
                          **_: Any) -> dict:
        action = _require_str(action, "action", max_length=32)
        actions = {"list", "get", "upsert", "delete", "restore", "revisions", "suggest"}
        if action not in actions:
            raise _invalid("action 必须是 " + "/".join(sorted(actions)))
        base = "/api/v1/annotations"
        if action in {"get", "upsert", "delete", "restore", "revisions"}:
            build_id = _require_str(build_id, "build_id", max_length=128)
            var_key = _require_str(var_key, "var_key", max_length=128)
            path = base + "/" + urlparse.quote(build_id, safe="") + "/" + urlparse.quote(var_key, safe="")
        if action == "list":
            params = {}
            for name, value in (("build_id", build_id), ("var_key", var_key), ("query", query),
                                ("tag", tag), ("file", file), ("provenance", provenance)):
                if value is not None:
                    params[name] = _require_str(value, name, max_length=400)
            params["limit"] = _require_int(limit, "limit", minimum=1, maximum=500)
            params["offset"] = _require_int(offset, "offset", minimum=0, maximum=10_000_000)
            return {"ok": True, "annotations": self._annotation_request("GET", base, params=params)}
        if action == "suggest":
            if not isinstance(var, dict) or not isinstance(source_text, str):
                raise _invalid("suggest 需要 var 对象和 source_text 字符串")
            return {"ok": True, "suggestion": self._annotation_request(
                "POST", base + "/suggestions", body={"var": var, "source_text": source_text})}
        try:
            if action == "get":
                return {"ok": True, "found": True,
                        "annotation": self._annotation_request("GET", path)}
            if action == "revisions":
                return {"ok": True,
                        "revisions": self._annotation_request("GET", path + "/revisions")}
            if action == "upsert":
                if not isinstance(fields, dict):
                    raise _invalid("upsert 需要 fields 对象")
                body = dict(fields)
                if expected_revision is not None:
                    body["expected_revision"] = _require_int(
                        expected_revision, "expected_revision", minimum=0, maximum=2**31 - 1)
                body["force"] = bool(_optional_bool(force, "force") or False)
                return {"ok": True, "annotation": self._annotation_request("PUT", path, body=body)}
            if action == "restore":
                revision = _require_int(revision, "revision", minimum=1, maximum=2**31 - 1)
                body = {"revision": revision, "force": bool(_optional_bool(force, "force") or False)}
                if expected_revision is not None:
                    body["expected_revision"] = _require_int(
                        expected_revision, "expected_revision", minimum=0, maximum=2**31 - 1)
                return {"ok": True, "annotation": self._annotation_request(
                    "POST", path + "/restore", body=body)}
            params = {}
            if expected_revision is not None:
                params["expected_revision"] = _require_int(
                    expected_revision, "expected_revision", minimum=0, maximum=2**31 - 1)
            return {"ok": True, "deleted": self._annotation_request(
                "DELETE", path, params=params or None)}
        except ToolError as exc:
            if action == "get" and exc.code == "ANNOTATION_NOT_FOUND":
                return {"ok": True, "found": False, "annotation": None,
                        "build_id": build_id, "var_key": var_key}
            raise

    def organize_variables(self, device_id: str | None = None, query: str | None = None,
                           name: str | None = None, file: str | None = None,
                           type: str | None = None, encoding: str | None = None,
                           writable: bool | None = None, readable: bool | None = None,
                           groups: list | None = None, create_groups: bool = True,
                           period_ms: int | None = None, tags: list | None = None,
                           dry_run: bool = False, max_matches: int = 64, **_: Any) -> dict:
        filters = {"query": query, "name": name, "file": file, "type": type,
                   "encoding": encoding}
        if not any(value is not None for value in filters.values()):
            raise _invalid("至少提供 query/name/file/type/encoding 之一")
        groups = _require_list(groups, "groups", maximum=8) if groups is not None else []
        tags = _require_list(tags, "tags", maximum=32) if tags is not None else []
        if not groups and not tags:
            raise _invalid("groups 和 tags 至少提供一个")
        groups = list(dict.fromkeys(_require_str(value, "group", max_length=80).strip()
                                    for value in groups))
        tags = list(dict.fromkeys(_require_str(value, "tag", max_length=64).strip()
                                  for value in tags))
        if not isinstance(create_groups, bool) or not isinstance(dry_run, bool):
            raise _invalid("create_groups/dry_run 必须是布尔值")
        max_matches = _require_int(max_matches, "max_matches", minimum=1, maximum=200)
        snapshot = self._snapshot()
        device = self._selected_device(snapshot, device_id)
        if not device.get("active_index"):
            raise ToolError("NO_ACTIVE_INDEX", "设备尚未绑定固件索引")
        minimum = int(device.get("min_period") or 1)
        period = max(minimum, 20) if period_ms is None else _require_int(
            period_ms, "period_ms", minimum=minimum, maximum=65535)
        search = self.search_variables(
            device_id=device["device_id"], query=query, name=name, file=file, type=type,
            encoding=encoding, writable=writable, readable=readable,
            limit=max_matches, offset=0,
        )
        if search["total"] > max_matches:
            raise ToolError(
                "MATCH_LIMIT", f"匹配到 {search['total']} 个变量，超过上限 {max_matches}；请缩小条件",
                details={"total": search["total"], "max_matches": max_matches,
                         "sample": search["variables"]},
            )
        matched = search["variables"]
        summary = [{"key": item["key"], "name": item.get("name"), "file": item.get("file"),
                    "line": item.get("line")} for item in matched]
        if not matched:
            return {"ok": True, "matched": 0, "variables": [], "groups": [], "tags": [],
                    "dry_run": dry_run, "message": "没有匹配的变量"}
        if dry_run:
            return {"ok": True, "matched": len(matched), "variables": summary,
                    "groups": groups, "tags": tags, "period_ms": period,
                    "dry_run": True}
        keys = [item["key"] for item in matched]
        group_results = []
        if groups:
            view = self._group_view(snapshot, device["device_id"])
            if not view.get("scheme") or not view.get("context", {}).get("scheme_id"):
                raise ToolError("NO_ACTIVE_SCHEME", "请先选择或创建方案")
            if not view.get("independent_switches") or not view.get("build_id"):
                raise ToolError("GROUPS_UNAVAILABLE", "当前设备或网关不支持共享分组")
            for spec in groups:
                current = next((group for group in view["groups"]
                                if group.get("id") == spec or group.get("name") == spec), None)
                if current is None:
                    if not create_groups:
                        raise ToolError("GROUP_NOT_FOUND", f"找不到分组 {spec}")
                    view = self._edit_group(
                        device["device_id"], view["context"], "create", None,
                        {"name": spec, "variables": {key: period for key in keys}},
                    )
                    group = next(group for group in view["groups"] if group.get("name") == spec)
                    group_results.append({"group": spec, "id": group["id"], "created": True,
                                          "added": len(keys), "existing": 0})
                else:
                    existing = current.get("variables") or {}
                    additions = {key: period for key in keys if key not in existing}
                    if additions:
                        view = self._edit_group(
                            device["device_id"], view["context"], "update", current["id"],
                            {"variables": additions},
                        )
                    group_results.append({"group": current["name"], "id": current["id"],
                                          "created": False, "added": len(additions),
                                          "existing": len(keys) - len(additions)})
        tag_results = []
        if tags:
            build_id = device.get("build_id") or matched[0].get("build_id")
            if not build_id:
                raise ToolError("INDEX_MISMATCH", "缺少固件 build_id，无法写入标注")
            for item in matched:
                key = item["key"]
                found = self.manage_annotation(
                    action="get", build_id=build_id, var_key=key,
                )
                if found.get("found"):
                    existing = found["annotation"]
                    merged = list(dict.fromkeys([*(existing.get("tags") or []), *tags]))
                    if merged == (existing.get("tags") or []):
                        tag_results.append({"key": key, "status": "unchanged",
                                            "revision": existing.get("revision")})
                        continue
                    saved = self.manage_annotation(
                        action="upsert", build_id=build_id, var_key=key,
                        fields={"tags": merged},
                        expected_revision=existing.get("revision"),
                    )["annotation"]
                else:
                    saved = self.manage_annotation(
                        action="upsert", build_id=build_id, var_key=key,
                        fields={"tags": tags}, expected_revision=0,
                    )["annotation"]
                tag_results.append({"key": key, "status": "updated",
                                    "revision": saved.get("revision")})
        return {"ok": True, "matched": len(matched), "variables": summary,
                "groups": group_results, "tags": tag_results,
                "dry_run": False}

    def list_log_sites(self, device_id: str, query: str | None = None,
                       file: str | None = None, limit: int | None = None,
                       offset: int | None = None, **_: Any) -> dict:
        device_id = _require_str(device_id, "device_id", max_length=200)
        query = _optional_str(query, "query", max_length=300)
        file = _optional_str(file, "file", max_length=400)
        limit = _optional_int(limit, "limit", minimum=1, maximum=200, default=100)
        offset = _optional_int(offset, "offset", minimum=0, maximum=10_000_000, default=0)
        view = self._get_logs(device_id)
        catalog = [item for item in (self._site_view(site) for site in (view.get("sites") or [])) if item]
        folded_file = file.replace("\\", "/").casefold() if file is not None else None
        filtered = []
        for site in catalog:
            source = str(site.get("source") or "")
            haystack = "\n".join((source, str(site.get("line")), str(site.get("format") or ""))).casefold()
            if query is not None and query.casefold() not in haystack:
                continue
            if folded_file is not None and folded_file not in source.replace("\\", "/").casefold():
                continue
            filtered.append(site)
        total = len(filtered)
        page = filtered[offset:offset + limit]
        result = {
            "ok": True,
            "device_id": device_id,
            "session_id": view.get("session_id"),
            "build_id": view.get("build_id"),
            "online": bool(view.get("online")),
            "supported": bool(view.get("supported")),
            "active": list(view.get("active") or []),
            "persistent": list(view.get("persistent") or []),
            "temporary": list(view.get("temporary") or []),
            "group_sites": list(view.get("group_sites") or []),
            "error": view.get("error"),
            "total": total,
            "offset": offset,
            "limit": limit,
            "has_more": offset + len(page) < total,
            "sites": page,
        }
        if not view.get("supported"):
            result["hint"] = ("当前设备/固件不支持 LOG，或网关未启用日志目录（CAPS_EXT LOG / SMARTCAR_LOGS）。")
        elif not catalog:
            result["hint"] = ("当前固件尚无已验证的 LOG 目录；请先在网关导入与 AXF 匹配的 E18-log-index.json。")
        return result

    def query_logs(self, device_id: str, site_ids: list | None = None,
                   limit: int | None = None, tail: bool | None = None,
                   include_catalog: bool | None = None, **_: Any) -> dict:
        device_id = _require_str(device_id, "device_id", max_length=200)
        if site_ids is not None:
            site_ids = _require_list(site_ids, "site_ids", minimum=0, maximum=48)
            if any(type(item) is not int or item < 1 for item in site_ids):
                raise _invalid("site_ids 必须是正整数数组")
            if len(set(site_ids)) != len(site_ids):
                raise _invalid("site_ids 不能重复")
        limit = _optional_int(limit, "limit", minimum=1, maximum=200, default=50)
        tail = True if tail is None else _optional_bool(tail, "tail")
        include_catalog = (False if include_catalog is None
                           else _optional_bool(include_catalog, "include_catalog"))
        view = self._get_logs(device_id)
        catalog = [item for item in (self._site_view(site) for site in (view.get("sites") or [])) if item]
        catalog_by_id = {site["id"]: site for site in catalog}
        if site_ids is not None:
            allowed = set(catalog_by_id)
            bad = [item for item in site_ids if item not in allowed]
            if bad:
                code = "LOG_SITE_INVALID"
                message = f"site_ids 不在当前已验证目录：{bad}"
                if not catalog:
                    code = "LOG_CATALOG_UNAVAILABLE"
                    message = "当前固件尚无已验证 LOG 目录，无法按 site_ids 查询"
                raise ToolError(code, message,
                                details={"invalid": bad, "catalog_size": len(catalog)})
        records = view.get("records") if isinstance(view.get("records"), list) else []
        filtered = []
        for record in records:
            if not isinstance(record, dict):
                continue
            site = catalog_by_id.get(record.get("site"), {})
            if site_ids is not None and record.get("site") not in site_ids:
                continue
            item = dict(record)
            item["site_key"] = site.get("key")
            item["source"] = site.get("source")
            item["line"] = site.get("line")
            filtered.append(item)
        total_available = len(filtered)
        page = filtered[-limit:] if tail else filtered[:limit]
        result = {
            "ok": True,
            "device_id": device_id,
            "session_id": view.get("session_id"),
            "build_id": view.get("build_id"),
            "online": bool(view.get("online")),
            "supported": bool(view.get("supported")),
            "active": list(view.get("active") or []),
            "persistent": list(view.get("persistent") or []),
            "temporary": list(view.get("temporary") or []),
            "error": view.get("error"),
            "stats": view.get("stats") or {},
            "records": page,
            "returned": len(page),
            "available_in_view": total_available,
            "limit": limit,
            "tail": tail,
            "cache_limit": 200,
            "note": (
                "LOG 记录为网关有界内存缓存（每设备约 200 条）中当前对 AI 可见的站点：已开启的日志组 + 旧版方案规则 + "
                "AI 自己的临时订阅；不含其他客户端的临时 LOG。完整历史请用 smartcar_query_history。"),
        }
        if include_catalog:
            result["catalog"] = catalog
        return result

    # -- variable subscriptions -------------------------------------------

    def _resolve_subscription(self, table: dict[str, dict], *, subscription_id: str | None,
                              device_id: str | None, label: str) -> dict:
        subscription_id = _optional_str(subscription_id, "subscription_id", max_length=100)
        device_id = _optional_str(device_id, "device_id", max_length=200)
        if subscription_id is None and device_id is None:
            raise _invalid("需要 subscription_id 或 device_id")
        if subscription_id is not None:
            for record in table.values():
                if record["subscription_id"] == subscription_id:
                    if device_id is not None and record["device_id"] != device_id:
                        raise _invalid("subscription_id 与 device_id 不匹配")
                    return record
            raise ToolError("SUBSCRIPTION_NOT_FOUND",
                            f"找不到 {label} 订阅 {subscription_id}（可能已释放/过期/进程重启）")
        for record in table.values():
            if record["device_id"] == device_id:
                return record
        raise ToolError("SUBSCRIPTION_NOT_FOUND",
                        f"设备 {device_id} 没有活动中的 {label} 订阅")

    @staticmethod
    def _public_subscription(record: dict, now_ms: int, mono: float) -> dict:
        return {
            "subscription_id": record["subscription_id"],
            "device_id": record["device_id"],
            "session_id": record["session_id"],
            "index_digest": record.get("index_digest"),
            "build_id": record.get("build_id"),
            "entries": dict(record.get("entries") or {}),
            "ttl_ms": TEMPORARY_TTL_MS,
            "expires_at": record["expires_at_ms"],
            "expires_at_iso": _iso(record["expires_at_ms"]),
            "expires_in_ms": max(0, int((record["expires_mono"] - mono) * 1000)),
            "renewed_at": record["renewed_at_ms"],
            "expired": mono >= record["expires_mono"],
            "source": "gateway:watch_temporary",
        }

    def _temp_watch(self, snapshot: dict, device: dict, key: str, period: int | None) -> dict:
        answer = self._workspace(snapshot, device, "watch_temporary", key=key, period=period)
        entries = answer.get("entries") if isinstance(answer, dict) else None
        if not isinstance(entries, dict):
            raise ToolError("GATEWAY_PROTOCOL_ERROR",
                            "watch_temporary 响应缺少 entries（网关版本可能不兼容）")
        if period is None and key in entries:
            raise ToolError("SUBSCRIPTION_NOT_RELEASED",
                            f"网关仍保留临时订阅 {key}；请稍后重试或等待 15 秒 TTL 清理")
        if period is not None and entries.get(key) != period:
            raise ToolError("SUBSCRIPTION_NOT_APPLIED",
                            f"网关未确认临时订阅 {key}={period} ms；收到 {entries.get(key)!r}")
        return answer

    def subscribe(self, device_id: str, variables: dict, session_id: str | None = None,
                  index_digest: str | None = None, **_: Any) -> dict:
        device_id = _require_str(device_id, "device_id", max_length=200)
        session_id = _optional_str(session_id, "session_id", max_length=200)
        index_digest = _optional_str(index_digest, "index_digest", max_length=200)
        if not isinstance(variables, Mapping) or not variables:
            raise _invalid("variables 必须是 {变量 key: 周期 ms} 的非空对象")
        if len(variables) > MAX_SUBSCRIPTION_VARIABLES:
            raise ToolError("SUBSCRIPTION_LIMIT",
                            f"单次最多订阅 {MAX_SUBSCRIPTION_VARIABLES} 个变量；收到 {len(variables)} 个")
        requested: dict[str, int] = {}
        for key, period in variables.items():
            if not isinstance(key, str) or not key or len(key) > 200:
                raise _invalid("variables 的 key 必须是非空字符串")
            if type(period) is not int:
                raise _invalid(f"variables[{key}] 必须是整数周期（ms）")
            if not 1 <= period <= 65535:
                raise ToolError("PERIOD_INVALID",
                                f"variables[{key}] 的周期 {period} ms 必须在 1–65535 ms 之间",
                                details={"key": key, "period_ms": period})
            requested[key] = period

        snapshot = self._snapshot()
        device = self._find_device(snapshot, device_id)
        if not device.get("online"):
            raise ToolError("DEVICE_OFFLINE", f"设备 {device_id} 离线，无法建立限时订阅",
                            details={"device_id": device_id})
        active_index = device.get("active_index")
        if not active_index:
            raise ToolError("NO_ACTIVE_INDEX",
                            f"设备 {device_id} 尚未绑定活动固件索引，无法解析变量",
                            details={"device_id": device_id})
        if session_id is not None and session_id != device.get("session_id"):
            raise ToolError("SESSION_MISMATCH", "设备会话已切换，请重新读取设备后再订阅",
                            details={"expected": device.get("session_id"), "received": session_id})
        if index_digest is not None and index_digest != active_index:
            raise ToolError("INDEX_MISMATCH", "设备活动索引已切换，请重新搜索变量后再订阅",
                            details={"expected": active_index, "received": index_digest})
        index = self._get_index(active_index)
        metas = {item.get("key"): item for item in index.get("variables", []) if isinstance(item, dict)}
        min_period = device.get("min_period") or 1
        for key, period in requested.items():
            meta = metas.get(key)
            if meta is None:
                raise ToolError("VARIABLE_NOT_FOUND",
                                f"变量 {key!r} 不在当前活动索引 {active_index} 中",
                                details={"device_id": device_id, "index_digest": active_index})
            if not meta.get("readable"):
                raise ToolError("VARIABLE_NOT_READABLE", f"变量 {key!r} 不可读")
            if period < min_period:
                raise ToolError("PERIOD_INVALID",
                                f"{key} 的周期 {period} ms 快于设备最小周期 {min_period} ms",
                                details={"key": key, "period_ms": period,
                                         "min_period_ms": min_period})

        existing = self._subscriptions.get(device_id)
        if existing is not None and (existing["session_id"] != device.get("session_id")
                                     or existing["index_digest"] != active_index):
            # A changed index with the same gateway session shares the temporary
            # identity: release old keys best effort before starting over.
            if existing["session_id"] == device.get("session_id"):
                for old_key in list(existing["entries"]):
                    try:
                        self._temp_watch(snapshot, device, old_key, None)
                    except ToolError:
                        break
            existing = None
        now_ms = self._now_ms()
        mono = self._mono()
        expired = bool(existing is not None and mono >= existing["expires_mono"])
        if existing is not None:
            subscription_id = existing["subscription_id"]
            if not expired:
                merged = dict(existing["entries"])
                merged.update(requested)
            else:
                # The previous gateway lease has expired; only the variables
                # explicitly requested now are re-established.
                merged = dict(requested)
        else:
            merged = dict(requested)
            subscription_id = _new_id("sub_")
        if len(merged) > MAX_SUBSCRIPTION_VARIABLES:
            raise ToolError("SUBSCRIPTION_LIMIT",
                            f"单设备最多 {MAX_SUBSCRIPTION_VARIABLES} 个临时变量；本次合并后为 {len(merged)} 个")
        if existing is None and device_id not in self._subscriptions and len(self._subscriptions) >= MAX_ACTIVE_DEVICES:
            raise ToolError("SUBSCRIPTION_LIMIT",
                            f"最多同时为 {MAX_ACTIVE_DEVICES} 台设备持有临时订阅；请先释放其他订阅")
        others = sum(len(record["entries"]) for name, record in self._subscriptions.items()
                     if name != device_id)
        if others + len(merged) > MAX_ACTIVE_SUBSCRIPTION_VARIABLES:
            raise ToolError("SUBSCRIPTION_LIMIT",
                            f"进程内临时变量总数上限 {MAX_ACTIVE_SUBSCRIPTION_VARIABLES}；"
                            f"其他设备已占用 {others} 个，本次需要 {len(merged)} 个")

        if existing is None or expired:
            remove = [key for key in (existing["entries"] if existing else {}) if key not in merged]
            add = list(merged.items())
        else:
            remove = []
            add = [(key, period) for key, period in merged.items()
                   if existing["entries"].get(key) != period]
        try:
            for key in remove:
                self._temp_watch(snapshot, device, key, None)
            for key, period in add:
                self._temp_watch(snapshot, device, key, period)
            if not add and not remove:
                self._workspace(snapshot, device, "watch_renew")
        except ToolError:
            # Do not keep local state that claims a renewal the gateway did not
            # confirm.  Any partially applied temporary demand expires in <=15 s.
            if existing is not None and not expired:
                self._subscriptions[device_id] = existing
            else:
                self._subscriptions.pop(device_id, None)
            raise
        record = {
            "subscription_id": subscription_id,
            "device_id": device_id,
            "session_id": device.get("session_id"),
            "index_digest": active_index,
            "build_id": device.get("build_id"),
            "entries": merged,
            "ttl_ms": TEMPORARY_TTL_MS,
            "created_at_ms": existing["created_at_ms"] if existing else now_ms,
            "renewed_at_ms": now_ms,
            "expires_at_ms": now_ms + TEMPORARY_TTL_MS,
            "expires_mono": mono + TEMPORARY_TTL_MS / 1000.0,
        }
        self._subscriptions[device_id] = record
        result = self._public_subscription(record, now_ms, mono)
        result.update({
            "ok": True,
            "changed": {"added_or_updated": [key for key, _ in add], "removed": remove},
            "renew_after_ms": 5_000,
            "hint": ("AI 自己的限时临时需求：不改方案/持久 Watch，/api/v1/demand 中来源显示为 "
                     "temporary；请约每 5 秒 smartcar_renew_subscription，停止续约 15 秒后网关自动清理。"),
        })
        return result

    def renew_subscription(self, subscription_id: str | None = None,
                           device_id: str | None = None, **_: Any) -> dict:
        record = self._resolve_subscription(self._subscriptions, subscription_id=subscription_id,
                                            device_id=device_id, label="变量")
        snapshot = self._snapshot()
        device = self._find_device(snapshot, record["device_id"])
        if device.get("session_id") != record["session_id"]:
            self._subscriptions.pop(record["device_id"], None)
            raise ToolError("SESSION_MISMATCH",
                            "设备会话已切换，旧限时订阅已失效；请重新 smartcar_subscribe",
                            details={"device_id": record["device_id"]})
        if not device.get("online"):
            raise ToolError("DEVICE_OFFLINE", f"设备 {record['device_id']} 离线，无法续约",
                            details={"device_id": record["device_id"]})
        if device.get("active_index") != record["index_digest"]:
            self._subscriptions.pop(record["device_id"], None)
            raise ToolError("SUBSCRIPTION_EXPIRED",
                            "设备活动索引已切换，旧限时订阅已失效；请重新 smartcar_subscribe",
                            details={"device_id": record["device_id"]})
        try:
            answer = self._workspace(snapshot, device, "watch_renew")
        except ToolError as exc:
            if exc.code == "SESSION_MISMATCH":
                self._subscriptions.pop(record["device_id"], None)
            raise
        entries = answer.get("entries") if isinstance(answer, dict) else None
        if not isinstance(entries, dict):
            raise ToolError("GATEWAY_PROTOCOL_ERROR", "watch_renew 响应缺少 entries")
        if not entries:
            self._subscriptions.pop(record["device_id"], None)
            raise ToolError("SUBSCRIPTION_EXPIRED",
                            "AI 限时订阅已过期（网关返回空 entries）；请重新调用 smartcar_subscribe",
                            details={"subscription_id": record["subscription_id"],
                                     "device_id": record["device_id"]})
        now_ms, mono = self._now_ms(), self._mono()
        dropped = sorted(set(record["entries"]) - set(entries))
        record["entries"] = dict(entries)
        record["renewed_at_ms"] = now_ms
        record["expires_at_ms"] = now_ms + TEMPORARY_TTL_MS
        record["expires_mono"] = mono + TEMPORARY_TTL_MS / 1000.0
        result = self._public_subscription(record, now_ms, mono)
        result.update({"ok": True, "renewed": True, "dropped_keys": dropped,
                       "renew_after_ms": 5_000})
        return result

    def release_subscription(self, subscription_id: str | None = None,
                             device_id: str | None = None, keys: list | None = None,
                             **_: Any) -> dict:
        record = self._resolve_subscription(self._subscriptions, subscription_id=subscription_id,
                                            device_id=device_id, label="变量")
        targets: list[str]
        if keys is not None:
            keys = _require_list(keys, "keys", minimum=1, maximum=MAX_SUBSCRIPTION_VARIABLES)
            if any(not isinstance(key, str) or not key for key in keys):
                raise _invalid("keys 必须是非空字符串数组")
            targets = list(dict.fromkeys(keys))
        else:
            targets = list(record["entries"])
        not_found = [key for key in targets if key not in record["entries"]]
        targets = [key for key in targets if key in record["entries"]]
        base = {
            "ok": True,
            "subscription_id": record["subscription_id"],
            "device_id": record["device_id"],
            "requested_keys": list(keys) if keys is not None else None,
            "released_keys": [],
            "not_in_subscription": not_found,
            "remaining_entries": dict(record["entries"]),
        }
        if not targets:
            return base
        try:
            snapshot = self._snapshot()
            device = self._find_device(snapshot, record["device_id"])
        except ToolError as exc:
            self._subscriptions.pop(record["device_id"], None)
            base.update({"released_keys": targets, "remaining_entries": {},
                         "gateway": "not_confirmed_ttl_expiry",
                         "warning": f"无法联系网关确认释放（{exc.code}: {exc.message}）；"
                                    f"已清除本地订阅，网关将在 15 秒 TTL 内自动清理。"})
            return base
        if device.get("session_id") != record["session_id"]:
            self._subscriptions.pop(record["device_id"], None)
            base.update({"released_keys": targets, "remaining_entries": {},
                         "gateway": "session_changed",
                         "note": "设备会话已切换，旧会话的临时需求已随会话失效/将在 TTL 内清理。"})
            return base
        if not device.get("online"):
            self._subscriptions.pop(record["device_id"], None)
            base.update({"released_keys": targets, "remaining_entries": {},
                         "gateway": "device_offline",
                         "note": "设备离线；临时需求将随会话/TTL 清理。"})
            return base
        remaining = dict(record["entries"])
        warning = ""
        for key in targets:
            try:
                self._temp_watch(snapshot, device, key, None)
            except ToolError as exc:
                warning = f"{exc.code}: {exc.message}"
                break
            remaining.pop(key, None)
            base["released_keys"].append(key)
        base["remaining_entries"] = remaining
        if remaining:
            record["entries"] = remaining
            record["expires_mono"] = self._mono() + TEMPORARY_TTL_MS / 1000.0
            record["expires_at_ms"] = self._now_ms() + TEMPORARY_TTL_MS
            record["renewed_at_ms"] = self._now_ms()
            base.update({"gateway": "released", "subscription_id": record["subscription_id"]})
        else:
            self._subscriptions.pop(record["device_id"], None)
            base.update({"gateway": "released", "subscription_id": None})
        if warning:
            base.update({"gateway": "partially_unconfirmed_ttl_expiry", "warning": warning})
            if not remaining:
                self._subscriptions.pop(record["device_id"], None)
                base["subscription_id"] = None
        return base

    # -- LOG subscriptions -------------------------------------------------

    def _public_log_subscription(self, record: dict, mono: float) -> dict:
        return {
            "subscription_id": record["subscription_id"],
            "device_id": record["device_id"],
            "session_id": record["session_id"],
            "build_id": record.get("build_id"),
            "sites": sorted(record["sites"]),
            "period_ms": record["period_ms"],
            "alarm": record["alarm"],
            "ttl_ms": TEMPORARY_TTL_MS,
            "expires_at": record["expires_at_ms"],
            "expires_at_iso": _iso(record["expires_at_ms"]),
            "expires_in_ms": max(0, int((record["expires_mono"] - mono) * 1000)),
            "renewed_at": record["renewed_at_ms"],
            "expired": mono >= record["expires_mono"],
            "source": "gateway:logs:temporary",
        }

    def subscribe_logs(self, device_id: str, sites: list, period_ms: int | None = None,
                       alarm: bool | None = None, session_id: str | None = None,
                       index_digest: str | None = None, **_: Any) -> dict:
        device_id = _require_str(device_id, "device_id", max_length=200)
        session_id = _optional_str(session_id, "session_id", max_length=200)
        index_digest = _optional_str(index_digest, "index_digest", max_length=200)
        sites = _require_list(sites, "sites", minimum=1, maximum=MAX_LOG_SITES)
        if any(type(item) is not int or item < 1 for item in sites):
            raise _invalid("sites 必须是正整数数组（来自 smartcar_list_log_sites 的 id）")
        if len(set(sites)) != len(sites):
            raise _invalid("sites 不能重复")
        period_ms = _optional_int(period_ms, "period_ms", minimum=1, maximum=65535, default=100)
        alarm = False if alarm is None else _optional_bool(alarm, "alarm")

        snapshot = self._snapshot()
        device = self._find_device(snapshot, device_id)
        if not device.get("online"):
            raise ToolError("DEVICE_OFFLINE", f"设备 {device_id} 离线，无法订阅 LOG",
                            details={"device_id": device_id})
        active_index = device.get("active_index")
        if session_id is not None and session_id != device.get("session_id"):
            raise ToolError("SESSION_MISMATCH", "设备会话已切换，请重新读取设备后再订阅 LOG",
                            details={"expected": device.get("session_id"), "received": session_id})
        if index_digest is not None and index_digest != active_index:
            raise ToolError("INDEX_MISMATCH", "设备活动索引已切换，请重新读取 LOG 目录后再订阅",
                            details={"expected": active_index, "received": index_digest})
        view = self._get_logs(device_id)
        if not view.get("supported"):
            raise ToolError("LOG_UNSUPPORTED",
                            "当前固件未启用 LOG（CAPS_EXT LOG）或网关日志服务未启用",
                            details={"device_id": device_id, "error": view.get("error")})
        catalog = {item["id"] for item in (self._site_view(site) for site in (view.get("sites") or [])) if item}
        if not catalog:
            raise ToolError("LOG_CATALOG_UNAVAILABLE",
                            "当前固件尚无已验证 LOG 目录；请先导入与 AXF 匹配的 E18-log-index.json",
                            details={"device_id": device_id})
        bad = [site for site in sites if site not in catalog]
        if bad:
            raise ToolError("LOG_SITE_INVALID",
                            f"LOG 站点不在当前已验证目录：{bad}",
                            details={"invalid": bad, "catalog_size": len(catalog)})
        if view.get("session_id") != device.get("session_id"):
            raise ToolError("SESSION_MISMATCH", "LOG 视图与设备会话不一致，请稍后重试")

        existing = self._log_subscriptions.get(device_id)
        if existing is not None and (existing["session_id"] != view.get("session_id")
                                     or existing["build_id"] != view.get("build_id")):
            existing = None
        mono, now_ms = self._mono(), self._now_ms()
        expired = bool(existing is not None and mono >= existing["expires_mono"])
        merged = set(sites)
        if existing is not None and not expired:
            merged |= set(existing["sites"])
        merged_sorted = sorted(merged)
        if len(merged_sorted) > MAX_LOG_SITES:
            raise ToolError("SUBSCRIPTION_LIMIT",
                            f"AI LOG 临时订阅最多 {MAX_LOG_SITES} 个站点；本次合并后为 {len(merged_sorted)} 个")
        body = {
            "action": "select",
            "session_id": view.get("session_id"),
            "sites": merged_sorted,
            "period_ms": period_ms,
            "alarm": alarm,
            "persistent": False,
        }
        answer = self._post_logs(device_id, body, "select")
        confirmed = answer.get("temporary")
        if not isinstance(confirmed, list) or sorted(confirmed) != merged_sorted:
            raise ToolError("LOG_SUBSCRIPTION_NOT_APPLIED",
                            "网关未确认 AI 的 LOG 临时订阅；响应 temporary 与请求不一致",
                            details={"requested": merged_sorted,
                                     "confirmed": confirmed if isinstance(confirmed, list) else None})
        record = {
            "subscription_id": existing["subscription_id"] if existing else _new_id("logsub_"),
            "device_id": device_id,
            "session_id": view.get("session_id"),
            "build_id": view.get("build_id"),
            "sites": merged_sorted,
            "period_ms": period_ms,
            "alarm": alarm,
            "created_at_ms": existing["created_at_ms"] if existing else now_ms,
            "renewed_at_ms": now_ms,
            "expires_at_ms": now_ms + TEMPORARY_TTL_MS,
            "expires_mono": mono + TEMPORARY_TTL_MS / 1000.0,
        }
        self._log_subscriptions[device_id] = record
        result = self._public_log_subscription(record, mono)
        result.update({"ok": True, "renew_after_ms": 5_000,
                       "hint": ("AI 自己的 LOG 临时订阅：persistent 永远 false，不进方案；"
                                "停止续约 15 秒后由 LogService 清理。")})
        return result

    def renew_logs(self, subscription_id: str | None = None,
                   device_id: str | None = None, **_: Any) -> dict:
        record = self._resolve_subscription(self._log_subscriptions, subscription_id=subscription_id,
                                            device_id=device_id, label="LOG")
        snapshot = self._snapshot()
        device = self._find_device(snapshot, record["device_id"])
        if device.get("session_id") != record["session_id"]:
            self._log_subscriptions.pop(record["device_id"], None)
            raise ToolError("SESSION_MISMATCH",
                            "设备会话已切换，旧 LOG 临时订阅已失效；请重新 subscribe_logs",
                            details={"device_id": record["device_id"]})
        if not device.get("online"):
            raise ToolError("DEVICE_OFFLINE", f"设备 {record['device_id']} 离线，无法续约 LOG",
                            details={"device_id": record["device_id"]})
        try:
            answer = self._post_logs(record["device_id"], {
                "action": "renew", "session_id": record["session_id"]}, "renew")
        except ToolError as exc:
            if exc.code == "SESSION_MISMATCH":
                self._log_subscriptions.pop(record["device_id"], None)
            raise
        confirmed = answer.get("temporary")
        if not isinstance(confirmed, list) or not confirmed:
            self._log_subscriptions.pop(record["device_id"], None)
            raise ToolError("SUBSCRIPTION_EXPIRED",
                            "AI LOG 临时订阅已过期（网关返回空 temporary）；请重新 subscribe_logs",
                            details={"subscription_id": record["subscription_id"],
                                     "device_id": record["device_id"]})
        if sorted(confirmed) != sorted(record["sites"]):
            raise ToolError("SUBSCRIPTION_EXPIRED",
                            "网关确认的 LOG 站点与本地不一致，订阅已失效；请重新 subscribe_logs",
                            details={"expected": sorted(record["sites"]),
                                     "confirmed": sorted(confirmed)})
        mono, now_ms = self._mono(), self._now_ms()
        record["renewed_at_ms"] = now_ms
        record["expires_at_ms"] = now_ms + TEMPORARY_TTL_MS
        record["expires_mono"] = mono + TEMPORARY_TTL_MS / 1000.0
        result = self._public_log_subscription(record, mono)
        result.update({"ok": True, "renewed": True, "renew_after_ms": 5_000})
        return result

    def release_logs(self, subscription_id: str | None = None, device_id: str | None = None,
                     sites: list | None = None, **_: Any) -> dict:
        record = self._resolve_subscription(self._log_subscriptions, subscription_id=subscription_id,
                                            device_id=device_id, label="LOG")
        targets: list[int]
        if sites is not None:
            sites = _require_list(sites, "sites", minimum=1, maximum=MAX_LOG_SITES)
            if any(type(item) is not int or item < 1 for item in sites):
                raise _invalid("sites 必须是正整数数组")
            targets = list(dict.fromkeys(sites))
        else:
            targets = list(record["sites"])
        not_found = [item for item in targets if item not in record["sites"]]
        targets = [item for item in targets if item in record["sites"]]
        base = {
            "ok": True,
            "subscription_id": record["subscription_id"],
            "device_id": record["device_id"],
            "requested_sites": list(sites) if sites is not None else None,
            "released_sites": [],
            "not_in_subscription": not_found,
            "remaining_sites": sorted(record["sites"]),
        }
        if not targets:
            return base
        remaining = sorted(set(record["sites"]) - set(targets))
        try:
            snapshot = self._snapshot()
            device = self._find_device(snapshot, record["device_id"])
        except ToolError as exc:
            self._log_subscriptions.pop(record["device_id"], None)
            base.update({"released_sites": targets, "remaining_sites": [],
                         "gateway": "not_confirmed_ttl_expiry",
                         "warning": f"无法联系网关确认释放（{exc.code}: {exc.message}）；"
                                    f"已清除本地订阅，LogService 将在 15 秒 TTL 内清理临时站点。"})
            return base
        if device.get("session_id") != record["session_id"]:
            self._log_subscriptions.pop(record["device_id"], None)
            base.update({"released_sites": targets, "remaining_sites": [],
                         "gateway": "session_changed",
                         "note": "设备会话已切换，旧会话的 LOG 临时订阅已随会话清理。"})
            return base
        if not device.get("online"):
            self._log_subscriptions.pop(record["device_id"], None)
            base.update({"released_sites": targets, "remaining_sites": [],
                         "gateway": "device_offline",
                         "note": "设备离线；临时 LOG 需求将随会话/TTL 清理。"})
            return base
        body = {
            "action": "select",
            "session_id": record["session_id"],
            "sites": remaining,
            "period_ms": record["period_ms"],
            "alarm": record["alarm"],
            "persistent": False,
        }
        try:
            answer = self._post_logs(record["device_id"], body, "select")
        except ToolError as exc:
            self._log_subscriptions.pop(record["device_id"], None)
            base.update({"released_sites": targets, "remaining_sites": [],
                         "gateway": "unconfirmed_ttl_expiry",
                         "warning": f"释放请求未被网关确认（{exc.code}: {exc.message}）；"
                                    f"已清除本地订阅，临时站点将在 15 秒 TTL 内清理。"})
            return base
        confirmed = answer.get("temporary")
        confirmed_sites = sorted(confirmed) if isinstance(confirmed, list) else []
        actually_released = sorted(set(record["sites"]) - set(confirmed_sites))
        base["released_sites"] = [item for item in targets if item in actually_released]
        if confirmed_sites:
            record["sites"] = confirmed_sites
            record["renewed_at_ms"] = self._now_ms()
            record["expires_at_ms"] = self._now_ms() + TEMPORARY_TTL_MS
            record["expires_mono"] = self._mono() + TEMPORARY_TTL_MS / 1000.0
            base.update({"remaining_sites": confirmed_sites, "gateway": "released",
                         "subscription_id": record["subscription_id"]})
        else:
            self._log_subscriptions.pop(record["device_id"], None)
            base.update({"remaining_sites": [], "gateway": "released",
                         "subscription_id": None})
        return base

    def list_subscriptions(self, **_: Any) -> dict:
        now_ms, mono = self._now_ms(), self._mono()
        return {
            "ok": True,
            "client_id": self.client_id,
            "temporary_ttl_ms": TEMPORARY_TTL_MS,
            "variables": [self._public_subscription(record, now_ms, mono)
                          for record in self._subscriptions.values()],
            "log": [self._public_log_subscription(record, mono)
                    for record in self._log_subscriptions.values()],
            "note": ("本地视图；网关按固定 15 秒 TTL 清理。退出/释放会显式撤销 AI 自己的需求，"
                     "不影响人工、其他客户端、方案、录制或持久 Watch。"),
        }

    # -- history -----------------------------------------------------------

    def query_history(self, resource: str | None = None, filters: dict | None = None,
                      **_: Any) -> dict:
        resource = "sessions" if resource is None else _require_str(resource, "resource", max_length=32)
        if resource not in HISTORY_RESOURCES:
            raise _invalid(f"resource 必须是 {list(HISTORY_RESOURCES)} 之一")
        if filters is None:
            filters = {}
        if not isinstance(filters, dict):
            raise _invalid("filters 必须是对象")
        allowed = set(HISTORY_FILTERS.get(resource, {"session_id"})) | {"scope"}
        if "scope" in filters:
            if filters["scope"] != "library":
                raise _invalid("filters.scope 仅支持 library")
            _require_str(filters.get("device_id"), "device_id", max_length=200)
            allowed.add("device_id")
        unknown = sorted(set(filters) - allowed)
        if unknown:
            raise _invalid(f"resource={resource} 不支持过滤字段：{', '.join(unknown)}",
                           allowed=sorted(allowed))
        template = self.history_routes[resource]
        params: dict[str, str] = {}
        for name, value in filters.items():
            if value is None:
                continue
            if isinstance(value, bool):
                params[name] = "true" if value else "false"
            elif isinstance(value, (list, tuple)):
                params[name] = ",".join(str(item) for item in value)
            elif isinstance(value, (str, int, float)):
                params[name] = str(value)
            else:
                raise _invalid(f"filters[{name}] 类型无效（应为标量或数组）")
        if resource == "session":
            session_id = params.pop("session_id", None)
            if not session_id:
                raise _invalid("resource=session 需要 filters.session_id")
            if "{session_id}" in template:
                route = template.replace("{session_id}", urlparse.quote(session_id, safe=""))
            else:
                route = template.rstrip("/") + "/" + urlparse.quote(session_id, safe="")
        else:
            route = template
        try:
            payload = self._call("GET", route, params=params or None)
        except ToolError as exc:
            status = exc.details.get("status")
            detail = str(exc.details.get("gateway_detail") or "")
            details = {"resource": resource, "route": route, "status": status,
                       "gateway_detail": detail}
            if exc.code == "GATEWAY_UNAVAILABLE":
                raise
            if status in (404, 405):
                generic = detail.strip().lower() in {"", "not found", "method not allowed"}
                if status == 405 or generic:
                    raise ToolError(
                        "P1_HISTORY_UNAVAILABLE",
                        f"P1 历史接口尚未接入或路由不匹配（GET {route}，HTTP {status}）。"
                        "请确认 app.py 已按 docs/后端-P1-接口说明.md 接线；可用 "
                        "--history-base / --history-routes 或 SMARTCAR_MCP_HISTORY_BASE / "
                        "SMARTCAR_MCP_HISTORY_ROUTES 配置。当前历史查询不可用。",
                        details={**details, "p1_dependency": "history"}) from None
                raise ToolError("HISTORY_NOT_FOUND", f"历史记录不存在：{detail}",
                                details=details) from None
            if status in (400, 422):
                raise ToolError("HISTORY_REJECTED",
                                f"历史查询参数被拒绝（HTTP {status}）：{detail}",
                                details=details) from None
            if status in (401, 403):
                raise ToolError("GATEWAY_FORBIDDEN",
                                f"网关拒绝历史查询（HTTP {status}）：{detail or '检查权限'}",
                                details=details) from None
            if exc.code == "GATEWAY_PROTOCOL_ERROR":
                raise
            raise ToolError("HISTORY_ERROR", f"历史查询失败：{exc.message}", details=details) from None
        result = {
            "ok": True,
            "resource": resource,
            "route": route,
            "filters": params,
            "data": payload,
        }
        if resource in {"sessions", "session", "segments", "samples", "events", "params", "stats"}:
            result["source"] = "P1 history"
        return result

    # -- authorized writes -------------------------------------------------

    def write_authorization_status(self, **_: Any) -> dict:
        return {"ok": True, "write": self._write_status(self._snapshot())}

    def write_parameters(self, device_id: str, items: list, session_id: str | None = None,
                         index_digest: str | None = None, persist: bool = False) -> dict:
        device_id = _require_str(device_id, "device_id", max_length=200)
        session_id = _optional_str(session_id, "session_id", max_length=200)
        index_digest = _optional_str(index_digest, "index_digest", max_length=200)
        if type(persist) is not bool:
            raise _invalid("persist 必须是布尔值")
        items = _require_list(items, "items", minimum=1, maximum=MAX_WRITE_ITEMS)
        for position, item in enumerate(items):
            if not isinstance(item, dict):
                raise _invalid(f"items[{position}] 必须是 {{key, value}} 对象")
            unknown = set(item) - {"key", "value"}
            if unknown:
                raise _invalid(f"items[{position}] 包含未知字段：{', '.join(sorted(unknown))}")
            if "key" not in item or "value" not in item:
                raise _invalid(f"items[{position}] 需要 key 和 value")
            if not isinstance(item["key"], str) or not item["key"] or len(item["key"]) > 200:
                raise _invalid(f"items[{position}].key 必须是非空字符串")
            value = item["value"]
            if value is None or isinstance(value, (list, dict)):
                raise _invalid(f"items[{position}].value 必须是数字、字符串或布尔值")
            if isinstance(value, float) and not math.isfinite(value):
                raise _invalid(f"items[{position}].value 必须是有限数字")
        keys = [item["key"] for item in items]
        if len(set(keys)) != len(keys):
            raise _invalid("items 中变量 key 不能重复（逐项写入，不合并）")

        try:
            snapshot = self._snapshot()
        except ToolError as exc:
            if exc.details.get("status") == 404:
                raise ToolError("WRITE_DISABLED", "网关未提供工作台权限信息") from exc
            raise
        device = self._find_device(snapshot, device_id)
        if snapshot.get("selected") != device_id:
            raise ToolError("DEVICE_NOT_SELECTED", "请在工作台选中目标设备")
        if not device.get("online"):
            raise ToolError("DEVICE_OFFLINE", "设备离线")
        if not device.get("session_id") or session_id and session_id != device["session_id"]:
            raise ToolError("SESSION_MISMATCH", "设备会话已切换")
        digest = device.get("active_index")
        if not digest or index_digest and index_digest != digest:
            raise ToolError("INDEX_MISMATCH", "请核对活动索引")
        allowed = self._write_status(snapshot)["variables"]
        for key in keys:
            if key not in allowed:
                raise ToolError("VARIABLE_NOT_ALLOWED", f"请在工作台勾选允许 MCP 修改 {key}")
        index = self._get_index(digest)
        metas = {m["key"]: m for m in index["variables"]}
        prepared = []
        for item in items:
            key = item["key"]
            meta = metas.get(key)
            if not meta or not meta.get("writable"):
                raise ToolError("VARIABLE_NOT_WRITABLE", f"{key} 不可写")
            try:
                value, expected = _normalize_value(meta, item["value"], index.get("endian", "little"))
            except ValueError as exc:
                raise ToolError("VALUE_INVALID", f"{key}: {exc}") from None
            prepared.append((key, value, expected))

        results = []
        fields = {}
        health = self._call("GET", "/api/v1/health")
        if health.get("mode") == "edge" or device.get("transport") == "remote":
            lease = self._workspace(snapshot, device, "control")
            if not isinstance(lease, dict) or not lease.get("control_id"):
                raise ToolError("CONTROL_UNAVAILABLE", "未取得车端控制权")
            fields["control_id"] = lease["control_id"]
            self._control = dict(device_id=device_id, **fields)
        response = {"ok": True, "device_id": device_id, "results": results, "persist": persist}
        try:
            for key, value, expected in prepared:
                version = device.get("writes", {}).get(key, {}).get("version", 0)
                answer = self._workspace(snapshot, device, "write", key=key, index=digest,
                                         value=value, write_version=version, persist=persist, **fields)
                if not isinstance(answer, dict) or answer.get("state") != "verified":
                    raise ToolError("WRITE_UNKNOWN", f"{key} 写入未验证，请核对设备状态",
                                    details={"gateway": answer})
                if answer.get("value") != expected:
                    raise ToolError("READBACK_MISMATCH", f"{key} 读回不一致")
                if persist and answer.get("flash") != "saved":
                    raise ToolError("FLASH_NOT_SAVED",
                                    f"{key} RAM 已写入，但 Flash 尚未确认保存",
                                    details={"gateway": answer})
                item_result = {"key": key, "state": "verified", "new_value": value,
                               "readback_value": answer["value"]}
                if persist:
                    item_result.update(flash=answer.get("flash"),
                                       flash_record=answer.get("flash_record"))
                results.append(item_result)
        except ToolError as exc:
            response.update(ok=False, error=exc.code, key=key)
            exc.details.update(results=results, key=key, not_attempted=keys[len(results)+1:])
            raise
        finally:
            if fields:
                try:
                    self._workspace(snapshot, device, "release", **fields)
                    self._control = None
                except ToolError as exc:
                    response["warning"] = exc.message
            if self.audit_path:
                try:
                    self.audit_path.parent.mkdir(parents=True, exist_ok=True)
                    record = dict(response, client_id=self.client_id, timestamp_ms=self._now_ms(),
                                  session_id=device["session_id"], index_digest=digest)
                    with self.audit_path.open("a", encoding="utf8") as log:
                        log.write(json.dumps(record, ensure_ascii=False) + "\n")
                except OSError as exc:
                    response["audit_warning"] = str(exc)
        return response

    # -- shutdown ----------------------------------------------------------

    def close(self) -> dict:
        """Release every AI-owned temporary demand and control lease (best effort)."""
        if self._closed:
            return dict(self._close_report or {})
        report: dict[str, Any] = {"variables": [], "log": [], "control": None, "errors": []}
        for record in list(self._subscriptions.values()):
            try:
                result = self.release_subscription(subscription_id=record["subscription_id"])
                report["variables"].append({
                    "device_id": record["device_id"],
                    "subscription_id": record["subscription_id"],
                    "released_keys": result.get("released_keys", []),
                    "gateway": result.get("gateway", "released"),
                })
            except Exception as exc:  # noqa: BLE001 - shutdown must always continue
                self._subscriptions.pop(record["device_id"], None)
                report["errors"].append(f"variable {record['device_id']}: {exc}")
        for record in list(self._log_subscriptions.values()):
            try:
                result = self.release_logs(subscription_id=record["subscription_id"])
                report["log"].append({
                    "device_id": record["device_id"],
                    "subscription_id": record["subscription_id"],
                    "released_sites": result.get("released_sites", []),
                    "gateway": result.get("gateway", "released"),
                })
            except Exception as exc:  # noqa: BLE001
                self._log_subscriptions.pop(record["device_id"], None)
                report["errors"].append(f"log {record['device_id']}: {exc}")
        # Release any control lease still held (e.g. if a previous call failed).
        control = self._control
        if control is not None:
            info: dict[str, Any] = {"acquired": True, "released": False}
            try:
                snapshot = self._snapshot()
                device = self._find_device(snapshot, control["device_id"])
                self._workspace(snapshot, device, "release", control_id=control["control_id"])
                info["released"] = True
            except ToolError as exc:
                info["warning"] = exc.message
                info["code"] = exc.code
            report["control"] = info
            self._control = None
        report["variable_subscriptions_remaining"] = len(self._subscriptions)
        report["log_subscriptions_remaining"] = len(self._log_subscriptions)
        self._subscriptions.clear()
        self._log_subscriptions.clear()
        self._closed = True
        self._close_report = report
        return dict(report)

    # -- dispatch ----------------------------------------------------------

    def call_tool(self, name: str, arguments: Any = None) -> dict:
        if self._closed:
            raise ToolError("SERVER_CLOSED", "MCP 服务已关闭，不能再调用工具")
        if name not in TOOL_SPECS:
            raise KeyError(name)
        if arguments is None:
            arguments = {}
        if not isinstance(arguments, dict):
            raise _invalid("arguments 必须是对象")
        schema = TOOL_SPECS[name]["inputSchema"]
        allowed = set(schema.get("properties", {}))
        unknown = sorted(set(arguments) - allowed)
        if unknown:
            raise _invalid(f"工具 {name} 不接受参数：{', '.join(unknown)}",
                           allowed=sorted(allowed))
        for required in schema.get("required", []):
            if required not in arguments:
                raise _invalid(f"工具 {name} 缺少必填参数：{required}")
        handler = getattr(self, TOOL_SPECS[name]["handler"])
        return handler(**arguments)
