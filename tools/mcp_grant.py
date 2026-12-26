#!/usr/bin/env python3
"""Legacy grant archive helper. Current MCP servers ignore these files.

Historical usage follows.

This tool only *prepares and manages* the human-maintained grant JSON file used
by ``smartcar_debug.mcp_server --write-auth``.  It never calls the gateway
parameter-write action, never sends PERSIST/Flash commands, never opens a
serial port and never touches the MCU.  It only performs read-only gateway
queries (``GET /api/v1/devices``, ``/workspace``, ``/indexes/{digest}``) to bind
a grant to the latest device session / active index / build ID and to resolve
human variable names into the stable 32-hex variable keys.

Token handling: the Bearer token is read only from ``--token-file`` or the
environment (``SMARTCAR_MCP_TOKEN`` / ``TOKEN``), never from command-line
arguments, and is never printed or embedded in output/errors.

Subcommands
-----------
``create``
    Query the gateway and generate a strict grant JSON file (or print a
    redacted summary with ``--dry-run``).
``revoke``
    Set ``"revoked": true`` for one ``grant_id`` in an existing grant file and
    atomically rewrite it.
``status``
    Inspect a grant file offline: remaining/expired/revoked/halted state;
    optionally read the MCP audit JSONL (and its ``.consumed.json`` ledger) to
    show used/remaining writes.  Never performs network requests.

Exit codes
----------
0 success
1 runtime / gateway transport / protocol / file IO failure
2 usage, configuration, grant schema or argument validation failure
  (including ``--allow-flash`` rejection)
3 target not found (device, active index, variable name/key, grant_id)
4 conflict / ambiguous variable name or grant_id / non-writable variable /
  index-device mismatch

Security note: this is a convenience tool around the existing grant-file and
audit mechanism, not a security system.  File permissions are set best-effort
(POSIX 0600) and a permission hint is printed; protect the grant file, audit
log and consumption ledger with OS permissions yourself.
"""

from __future__ import annotations

import argparse
import getpass
import json
import math
import os
from pathlib import Path
import re
import secrets
import ssl
import sys
import tempfile
import time
from datetime import datetime, timezone
from typing import Any, Mapping
from urllib import error as urlerror
from urllib import parse as urlparse
from urllib import request as urlrequest

TOOL_NAME = "mcp_grant"
VERSION = "1.0.0"
SERVER_NAME = "smartcar-debug-mcp"

DEFAULT_BASE_URL = "http://127.0.0.1:8765"
DEFAULT_TTL_SECONDS = 600
MAX_TTL_SECONDS = 31_536_000  # 365 days; keeps epoch ms in a sane range
DEFAULT_MAX_WRITES = 1
MAX_WRITES_LIMIT = 1000
MAX_WRITE_VARIABLES = 32
MAX_EPOCH_MS = 253_402_300_799_000  # 9999-12-31T23:59:59.999Z
DEFAULT_NOTE = "仅 RAM 写入，不保存 Flash（MCP 授权工具生成）"

GRANT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,99}$")
_GRANT_KEYS = frozenset({
    "version", "grant_id", "operator", "device_id", "session_id",
    "index_digest", "build_id", "variables", "expires_at", "max_writes",
    "allow_flash", "revoked", "note", "created_at",
})
_BEARER_RE = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{4,}")
_SENSITIVE_KEYS = frozenset({
    "token", "authorization", "password", "secret", "access_token", "bearer",
})

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_USAGE = 2
EXIT_NOT_FOUND = 3
EXIT_CONFLICT = 4
EXIT_INTERRUPTED = 130

PERMISSION_NOTE = (
    "授权文件应仅允许操作者/服务账号读写：本工具已尽力设置 POSIX 0600；"
    "Windows 请用文件属性/ACL 限制为当前用户。工具不提供额外安全加固，"
    "请自行保护授权文件、审计 JSONL 与 .consumed.json 账本。"
)


# ---------------------------------------------------------------------------
# Errors / redaction
# ---------------------------------------------------------------------------


class GrantError(Exception):
    """Expected CLI/tool failure with a stable code and exit code."""

    def __init__(self, code: str, message: str, *, exit_code: int = EXIT_ERROR,
                 details: dict | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.exit_code = int(exit_code)
        self.details = dict(details or {})

    def as_dict(self) -> dict:
        error: dict[str, Any] = {"code": self.code, "message": self.message}
        if self.details:
            error["details"] = self.details
        return {"ok": False, "error": error}


def redact_text(value: Any, secrets_: tuple[str, ...] | list[str] = ()) -> str:
    text = str(value)
    for secret in secrets_:
        if secret:
            text = text.replace(secret, "<redacted>")
    return _BEARER_RE.sub("Bearer <redacted>", text)


def redact_obj(value: Any, secrets_: tuple[str, ...] | list[str] = ()) -> Any:
    if isinstance(value, str):
        return redact_text(value, secrets_)
    if isinstance(value, dict):
        result: dict[str, Any] = {}
        for key, item in value.items():
            if str(key).lower() in _SENSITIVE_KEYS:
                result[key] = "<redacted>"
            else:
                result[key] = redact_obj(item, secrets_)
        return result
    if isinstance(value, list):
        return [redact_obj(item, secrets_) for item in value]
    if isinstance(value, tuple):
        return [redact_obj(item, secrets_) for item in value]
    return value


def _iso(epoch_ms: int) -> str:
    return datetime.fromtimestamp(epoch_ms / 1000, tz=timezone.utc).isoformat(
        timespec="milliseconds").replace("+00:00", "Z")


# ---------------------------------------------------------------------------
# Standard-library gateway HTTP client (Bearer token / optional private CA)
# ---------------------------------------------------------------------------


class GatewayClient:
    """Minimal injectable client interface used by tests and production."""

    def request(self, method: str, route: str, *, params: Mapping[str, Any] | None = None,
                body: Any = None) -> Any:
        raise NotImplementedError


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


def validate_base_url(raw: Any) -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise GrantError("INVALID_BASE_URL", "--base-url 不能为空", exit_code=EXIT_USAGE)
    value = raw.strip()
    if any(ch.isspace() for ch in value):
        raise GrantError("INVALID_BASE_URL", "--base-url 不能包含空白字符", exit_code=EXIT_USAGE)
    parts = urlparse.urlsplit(value)
    if parts.scheme.lower() not in {"http", "https"}:
        raise GrantError("INVALID_BASE_URL", "--base-url 必须以 http:// 或 https:// 开头",
                         exit_code=EXIT_USAGE)
    if not parts.hostname:
        raise GrantError("INVALID_BASE_URL", "--base-url 缺少主机名/IP", exit_code=EXIT_USAGE)
    if parts.username is not None or parts.password is not None:
        raise GrantError("INVALID_BASE_URL",
                         "--base-url 不能包含用户名或密码（token 请用 --token-file 或环境变量）",
                         exit_code=EXIT_USAGE)
    if parts.query or parts.fragment or "?" in value or "#" in value:
        raise GrantError("INVALID_BASE_URL", "--base-url 不能带查询参数或片段",
                         exit_code=EXIT_USAGE)
    try:
        port = parts.port
    except ValueError:
        raise GrantError("INVALID_BASE_URL", "--base-url 端口无效", exit_code=EXIT_USAGE) from None
    if port is not None and not 1 <= port <= 65535:
        raise GrantError("INVALID_BASE_URL", "--base-url 端口须在 1–65535 之间",
                         exit_code=EXIT_USAGE)
    return value.rstrip("/")


class UrllibGatewayClient(GatewayClient):
    """Standard-library JSON HTTP client for a Host or a directly targeted Edge."""

    def __init__(self, base_url: str, *, token: str = "", ca_file: str = "",
                 timeout: float = 10.0):
        self.base_url = validate_base_url(base_url)
        if not isinstance(token, str):
            raise GrantError("INVALID_TOKEN", "token 必须是字符串", exit_code=EXIT_USAGE)
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) \
                or not math.isfinite(timeout) or not 0 < timeout <= 120:
            raise GrantError("INVALID_TIMEOUT", "timeout 必须在 0–120 秒之间",
                             exit_code=EXIT_USAGE)
        if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in token):
            raise GrantError("INVALID_TOKEN", "token 不能包含控制字符", exit_code=EXIT_USAGE)
        self.token = token
        self.timeout = float(timeout)
        self._ssl = None
        try:
            if ca_file:
                path = Path(ca_file).expanduser()
                if not path.is_file():
                    raise GrantError("CA_NOT_FOUND", f"CA 文件不存在：{path}",
                                     exit_code=EXIT_USAGE)
                self._ssl = ssl.create_default_context(cafile=str(path))
            elif self.base_url.lower().startswith("https://"):
                self._ssl = ssl.create_default_context()
        except GrantError:
            raise
        except (OSError, ssl.SSLError) as exc:
            raise GrantError("CA_INVALID", f"无法加载 CA 证书：{type(exc).__name__}: {exc}",
                             exit_code=EXIT_USAGE) from None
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
                   "User-Agent": f"{SERVER_NAME}/{VERSION} (mcp_grant)"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        data = None
        if body is not None:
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
            detail = redact_text(detail, (self.token,))
            raise GatewayHttpError(exc.code, method, route, detail=detail,
                                   payload=payload) from None
        except (urlerror.URLError, TimeoutError, OSError) as exc:
            reason = getattr(exc, "reason", exc)
            message = redact_text(
                f"无法连接网关 {self.base_url}：{type(reason).__name__}: {reason}",
                (self.token,))
            raise GatewayTransportError(message) from None
        if not raw:
            return None
        try:
            return json.loads(raw.decode("utf-8", "replace"))
        except ValueError:
            raise GatewayTransportError("网关返回了非 JSON 响应") from None


# ---------------------------------------------------------------------------
# Token / argument helpers
# ---------------------------------------------------------------------------


def load_token(token_file: str | None, env: Mapping[str, str]) -> str:
    """Read a Bearer token from ``--token-file`` (preferred) or env; never print it."""
    if token_file is not None:
        if not isinstance(token_file, str) or not token_file.strip():
            raise GrantError("INVALID_TOKEN_FILE", "--token-file 不能为空",
                             exit_code=EXIT_USAGE)
        path = Path(token_file).expanduser()
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            raise GrantError("TOKEN_FILE_INVALID", f"token 文件不是有效 UTF-8：{path}",
                             exit_code=EXIT_USAGE) from None
        except OSError as exc:
            raise GrantError("TOKEN_FILE_UNREADABLE", f"无法读取 token 文件 {path}：{exc}",
                             exit_code=EXIT_USAGE) from None
        token = text.strip()
        if not token:
            raise GrantError("TOKEN_FILE_EMPTY", f"token 文件为空：{path}",
                             exit_code=EXIT_USAGE)
        if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in token):
            raise GrantError("TOKEN_FILE_INVALID",
                             f"token 文件必须只包含单行可见字符：{path}",
                             exit_code=EXIT_USAGE)
        return token
    for name in ("SMARTCAR_MCP_TOKEN", "TOKEN"):
        raw = env.get(name)
        if raw is None:
            continue
        token = raw.strip()
        if not token:
            continue
        if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in token):
            raise GrantError("INVALID_TOKEN", f"环境变量 {name} 含控制字符",
                             exit_code=EXIT_USAGE)
        return token
    return ""


def _parse_int_arg(raw: Any, name: str, minimum: int, maximum: int) -> int:
    if isinstance(raw, bool):
        raise GrantError(f"INVALID_{name.upper().replace('-', '_')}",
                         f"--{name} 必须是 {minimum}–{maximum} 的整数",
                         exit_code=EXIT_USAGE)
    if isinstance(raw, int):
        value = raw
    elif isinstance(raw, str):
        text = raw.strip()
        if not re.fullmatch(r"[+-]?\d+", text):
            raise GrantError(f"INVALID_{name.upper().replace('-', '_')}",
                             f"--{name} 必须是 {minimum}–{maximum} 的整数",
                             exit_code=EXIT_USAGE)
        value = int(text, 10)
    else:
        raise GrantError(f"INVALID_{name.upper().replace('-', '_')}",
                         f"--{name} 必须是 {minimum}–{maximum} 的整数",
                         exit_code=EXIT_USAGE)
    if not minimum <= value <= maximum:
        raise GrantError(f"INVALID_{name.upper().replace('-', '_')}",
                         f"--{name} 必须在 {minimum}–{maximum} 之间（当前 {value}）",
                         exit_code=EXIT_USAGE, details={"value": value,
                                                        "minimum": minimum,
                                                        "maximum": maximum})
    return value


def parse_epoch_ms_value(value: Any, *, field: str = "expires_at") -> int:
    """Parse epoch milliseconds or a timezone-aware ISO 8601 string to epoch ms."""
    if isinstance(value, bool):
        raise GrantError("EXPIRES_AT_INVALID",
                         f"{field} 必须是正数毫秒时间戳或带时区的 ISO 8601 字符串",
                         exit_code=EXIT_USAGE)
    if isinstance(value, (int, float)):
        if not math.isfinite(value) or value <= 0 or value > MAX_EPOCH_MS:
            raise GrantError("EXPIRES_AT_INVALID",
                             f"{field} 必须是有效的正数毫秒时间戳",
                             exit_code=EXIT_USAGE)
        return int(value)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            raise GrantError("EXPIRES_AT_INVALID", f"{field} 不能为空", exit_code=EXIT_USAGE)
        if re.fullmatch(r"\d+", text):
            number = int(text, 10)
            if number <= 0 or number > MAX_EPOCH_MS:
                raise GrantError("EXPIRES_AT_INVALID",
                                 f"{field} 毫秒时间戳超出有效范围", exit_code=EXIT_USAGE)
            return number
        normalized = text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text
        try:
            parsed = datetime.fromisoformat(normalized)
        except ValueError:
            raise GrantError("EXPIRES_AT_INVALID",
                             f"{field} 不是有效的 epoch 毫秒或 ISO 8601 时间",
                             exit_code=EXIT_USAGE) from None
        if parsed.tzinfo is None:
            raise GrantError("EXPIRES_AT_INVALID",
                             f"{field} 的 ISO 时间必须带时区（例如 +08:00 或 Z）",
                             exit_code=EXIT_USAGE)
        try:
            epoch_ms = int(parsed.timestamp() * 1000)
        except (OverflowError, OSError, ValueError):
            raise GrantError("EXPIRES_AT_INVALID", f"{field} 时间超出范围",
                             exit_code=EXIT_USAGE) from None
        if epoch_ms <= 0 or epoch_ms > MAX_EPOCH_MS:
            raise GrantError("EXPIRES_AT_INVALID", f"{field} 时间超出范围",
                             exit_code=EXIT_USAGE)
        return epoch_ms
    raise GrantError("EXPIRES_AT_INVALID",
                     f"{field} 必须是正数毫秒时间戳或带时区的 ISO 8601 字符串",
                     exit_code=EXIT_USAGE)


def _safe_getuser(env: Mapping[str, str]) -> str:
    for name in ("SMARTCAR_MCP_OPERATOR", "USERNAME", "USER"):
        value = env.get(name)
        if value and value.strip():
            return value.strip()
    try:
        return getpass.getuser() or "operator"
    except Exception:  # noqa: BLE001 - best effort default operator name
        return "operator"


def generate_grant_id(now_ms: int) -> str:
    date = datetime.fromtimestamp(now_ms / 1000, tz=timezone.utc).strftime("%Y%m%d")
    return f"grant-{date}-{secrets.token_hex(8)}"


def _expand_csv(values: list[str] | None) -> list[str]:
    result: list[str] = []
    for raw in values or []:
        if not isinstance(raw, str):
            continue
        for part in raw.split(","):
            item = part.strip()
            if item:
                result.append(item)
    return result


# ---------------------------------------------------------------------------
# Grant schema validation (mirrors docs/后端-P2-接口说明.md §8.2 / mcp_tools)
# ---------------------------------------------------------------------------


def validate_grant_entry(raw: Any) -> dict:
    """Strictly validate one grant object and return a normalized view."""
    if not isinstance(raw, dict):
        raise GrantError("INVALID_GRANT", "授权必须是 JSON 对象", exit_code=EXIT_USAGE)
    unknown = sorted(set(raw) - _GRANT_KEYS)
    if unknown:
        raise GrantError("INVALID_GRANT", f"授权包含未知字段：{', '.join(unknown)}",
                         exit_code=EXIT_USAGE)
    version = raw.get("version", 1)
    if type(version) is not int or version != 1:
        raise GrantError("INVALID_GRANT", "授权 version 必须为 1", exit_code=EXIT_USAGE)

    def text(name: str, *, required: bool = True, maximum: int = 200) -> str | None:
        value = raw.get(name)
        if value is None:
            if required:
                raise GrantError("INVALID_GRANT", f"授权缺少 {name}", exit_code=EXIT_USAGE)
            return None
        if not isinstance(value, str) or not value.strip() or len(value) > maximum:
            raise GrantError("INVALID_GRANT",
                             f"授权字段 {name} 必须是非空字符串（≤{maximum}）",
                             exit_code=EXIT_USAGE)
        return value

    grant_id = text("grant_id", maximum=100)
    if not GRANT_ID_RE.fullmatch(grant_id):
        raise GrantError("INVALID_GRANT",
                         "grant_id 只能包含字母、数字和 . _ : -，且以字母数字开头（≤100）",
                         exit_code=EXIT_USAGE)
    operator = text("operator", maximum=100)
    device_id = text("device_id")
    session_id = text("session_id")
    index_digest = text("index_digest")
    build_id = text("build_id", required=False)
    revoked = raw.get("revoked", False)
    if type(revoked) is not bool:
        raise GrantError("INVALID_GRANT", "revoked 必须是布尔值", exit_code=EXIT_USAGE)
    allow_flash = raw.get("allow_flash", False)
    if type(allow_flash) is not bool:
        raise GrantError("INVALID_GRANT", "allow_flash 必须是布尔值", exit_code=EXIT_USAGE)
    if allow_flash:
        raise GrantError(
            "FLASH_FORBIDDEN",
            "不开放 Flash 持久化：授权文件不得设置 allow_flash=true；MCP 只写 RAM，不发送 PERSIST。",
            exit_code=EXIT_USAGE)
    variables = raw.get("variables")
    if (not isinstance(variables, list) or not 1 <= len(variables) <= MAX_WRITE_VARIABLES
            or any(not isinstance(key, str) or not key or len(key) > 200 for key in variables)
            or len(set(variables)) != len(variables)):
        raise GrantError(
            "INVALID_GRANT",
            f"variables 必须是 1–{MAX_WRITE_VARIABLES} 个不重复的变量 key 字符串",
            exit_code=EXIT_USAGE)
    if "expires_at" not in raw:
        raise GrantError("INVALID_GRANT",
                         "授权缺少 expires_at（毫秒时间戳或带时区 ISO 8601）",
                         exit_code=EXIT_USAGE)
    expires_at_ms = parse_epoch_ms_value(raw.get("expires_at"), field="expires_at")
    max_writes = raw.get("max_writes")
    if type(max_writes) is not int or not 1 <= max_writes <= MAX_WRITES_LIMIT:
        raise GrantError("INVALID_GRANT",
                         f"max_writes 必须是 1–{MAX_WRITES_LIMIT} 的整数",
                         exit_code=EXIT_USAGE)
    for name in ("note", "created_at"):
        if name in raw:
            value = raw[name]
            if isinstance(value, bool) or not isinstance(value, (str, int, float)):
                raise GrantError("INVALID_GRANT", f"{name} 类型无效", exit_code=EXIT_USAGE)
    return {
        "version": 1,
        "grant_id": grant_id,
        "operator": operator,
        "device_id": device_id,
        "session_id": session_id,
        "index_digest": index_digest,
        "build_id": build_id,
        "variables": list(variables),
        "expires_at_ms": expires_at_ms,
        "max_writes": max_writes,
        "allow_flash": False,
        "revoked": revoked,
    }


# ---------------------------------------------------------------------------
# Gateway reads (read-only GETs only)
# ---------------------------------------------------------------------------


def gateway_get(client: GatewayClient, route: str, *, not_found_code: str | None = None,
                not_found_message: str | None = None) -> Any:
    try:
        return client.request("GET", route)
    except GatewayTransportError as exc:
        raise GrantError("GATEWAY_UNAVAILABLE", f"无法连接网关：{exc}",
                         exit_code=EXIT_ERROR, details={"route": route}) from None
    except GatewayHttpError as exc:
        details: dict[str, Any] = {"route": route, "status": exc.status}
        if exc.detail:
            details["gateway_detail"] = exc.detail
        if exc.status == 404 and not_found_code:
            raise GrantError(not_found_code,
                             not_found_message or f"网关找不到资源：{exc.detail or route}",
                             exit_code=EXIT_NOT_FOUND, details=details) from None
        if exc.status in (401, 403):
            raise GrantError(
                "GATEWAY_FORBIDDEN",
                f"网关拒绝访问（HTTP {exc.status}）：{exc.detail or '检查 token/配对/本机限制'}",
                exit_code=EXIT_ERROR, details=details) from None
        if exc.status == 405:
            raise GrantError("UNSUPPORTED_GATEWAY",
                             f"网关不支持 GET {route}（HTTP 405）；请检查网关版本/路由",
                             exit_code=EXIT_ERROR, details=details) from None
        if exc.status == 404:
            raise GrantError("NOT_FOUND", f"网关找不到资源：{exc.detail or route}",
                             exit_code=EXIT_NOT_FOUND, details=details) from None
        if exc.status == 409:
            raise GrantError("GATEWAY_CONFLICT", f"网关拒绝请求（冲突）：{exc.detail}",
                             exit_code=EXIT_ERROR, details=details) from None
        if exc.status == 422:
            raise GrantError("GATEWAY_REJECTED", f"网关拒绝请求：{exc.detail}",
                             exit_code=EXIT_ERROR, details=details) from None
        if exc.status and exc.status >= 500:
            raise GrantError("GATEWAY_ERROR",
                             f"网关内部错误（HTTP {exc.status}）：{exc.detail}",
                             exit_code=EXIT_ERROR, details=details) from None
        raise GrantError("GATEWAY_HTTP_ERROR",
                         f"网关返回 HTTP {exc.status}：{exc.detail}",
                         exit_code=EXIT_ERROR, details=details) from None


def _find_device(devices: list, device_id: str) -> dict | None:
    for item in devices:
        if isinstance(item, dict) and item.get("device_id") == device_id:
            return item
    return None


def resolve_index_variables(index: dict, index_digest: str,
                            variable_requests: list[tuple[str, str]]) -> list[dict]:
    variables = index.get("variables")
    if not isinstance(variables, list):
        raise GrantError("GATEWAY_PROTOCOL_ERROR",
                         "网关索引返回格式不符合预期（缺少 variables 数组）",
                         exit_code=EXIT_ERROR)
    by_key: dict[str, dict] = {}
    by_name: dict[str, list[dict]] = {}
    for item in variables:
        if not isinstance(item, dict):
            continue
        key = item.get("key")
        name = item.get("name")
        if isinstance(key, str) and key:
            by_key.setdefault(key, item)
        if isinstance(name, str):
            by_name.setdefault(name, []).append(item)

    resolved: list[dict] = []
    seen: set[str] = set()

    def add_item(item: dict, *, source: str, requested: str) -> None:
        key = item.get("key")
        if not isinstance(key, str) or not key:
            raise GrantError("GATEWAY_PROTOCOL_ERROR",
                             "网关索引中的变量缺少稳定 key",
                             exit_code=EXIT_ERROR)
        if item.get("writable") is False:
            raise GrantError(
                "VARIABLE_NOT_WRITABLE",
                f"变量 {item.get('name') or key!r}（key={key}）在当前索引中不可写，"
                "不能生成写入授权",
                exit_code=EXIT_CONFLICT,
                details={"requested": requested, "key": key,
                         "name": item.get("name"), "file": item.get("file"),
                         "index_digest": index_digest, "source": source})
        if key in seen:
            return
        seen.add(key)
        resolved.append({
            "key": key,
            "name": item.get("name"),
            "file": item.get("file"),
            "writable": item.get("writable"),
            "source": source,
            "requested": requested,
        })

    for source, requested in variable_requests:
        if source == "name":
            raw_name = requested
            matches = by_name.get(raw_name, [])
            if not matches:
                raise GrantError(
                    "VARIABLE_NOT_FOUND",
                    f"活动索引 {index_digest} 中找不到变量名 {raw_name!r}；"
                    "请先只读搜索确认变量名（需要精确匹配）",
                    exit_code=EXIT_NOT_FOUND,
                    details={"variable_name": raw_name, "index_digest": index_digest})
            keys_in_matches: list[str] = []
            for item in matches:
                key = item.get("key")
                if not isinstance(key, str) or not key:
                    raise GrantError("GATEWAY_PROTOCOL_ERROR",
                                     "网关索引中的变量缺少稳定 key", exit_code=EXIT_ERROR)
                if key not in keys_in_matches:
                    keys_in_matches.append(key)
            if len(keys_in_matches) > 1:
                raise GrantError(
                    "AMBIGUOUS_VARIABLE",
                    f"变量名 {raw_name!r} 在活动索引中匹配多个变量（{len(keys_in_matches)} 个）；"
                    "请改用 --var-key 精确指定稳定 key",
                    exit_code=EXIT_CONFLICT,
                    details={
                        "variable_name": raw_name,
                        "index_digest": index_digest,
                        "matches": [
                            {"key": item.get("key"), "name": item.get("name"),
                             "file": item.get("file")}
                            for item in matches
                        ],
                    })
            add_item(matches[0], source="name", requested=raw_name)
        else:
            key = requested.strip()
            item = by_key.get(key)
            if item is None:
                raise GrantError(
                    "VARIABLE_NOT_FOUND",
                    f"活动索引 {index_digest} 中找不到变量 key {key!r}",
                    exit_code=EXIT_NOT_FOUND,
                    details={"var_key": key, "index_digest": index_digest})
            add_item(item, source="key", requested=key)

    if len(resolved) > MAX_WRITE_VARIABLES:
        raise GrantError(
            "TOO_MANY_VARIABLES",
            f"授权 variables 最多 {MAX_WRITE_VARIABLES} 个（当前解析出 {len(resolved)} 个）",
            exit_code=EXIT_USAGE,
            details={"limit": MAX_WRITE_VARIABLES, "count": len(resolved)})
    if not resolved:
        raise GrantError("MISSING_VARIABLE", "至少提供 --variable-name 或 --var-key",
                         exit_code=EXIT_USAGE)
    return resolved


def resolve_grant_binding(client: GatewayClient, device_id: str,
                          variable_requests: list[tuple[str, str]]) -> dict:
    """Read /devices + /workspace + /indexes/{active_index} and resolve variables."""
    if not isinstance(device_id, str) or not device_id.strip():
        raise GrantError("INVALID_ARGUMENT", "--device-id 不能为空", exit_code=EXIT_USAGE)
    device_id = device_id.strip()
    devices_raw = gateway_get(client, "/api/v1/devices")
    if not isinstance(devices_raw, list):
        raise GrantError("GATEWAY_PROTOCOL_ERROR",
                         "网关 /api/v1/devices 返回格式不符合预期（应为数组）",
                         exit_code=EXIT_ERROR)
    workspace = gateway_get(client, "/api/v1/workspace")
    if not isinstance(workspace, dict) or not isinstance(workspace.get("devices"), list):
        raise GrantError("GATEWAY_PROTOCOL_ERROR",
                         "网关 /api/v1/workspace 返回格式不符合预期",
                         exit_code=EXIT_ERROR)
    ws_device = _find_device(workspace["devices"], device_id)
    if ws_device is None:
        known = sorted(item.get("device_id") for item in workspace["devices"]
                       if isinstance(item, dict) and isinstance(item.get("device_id"), str))
        raise GrantError(
            "DEVICE_NOT_FOUND",
            f"找不到设备 {device_id!r}；--device-id 必须是目标网关的设备键"
            "（Host 远端通常为 edge-…，直连 Edge 为 serial-…）",
            exit_code=EXIT_NOT_FOUND,
            details={"device_id": device_id, "known_device_ids": known})
    warnings: list[dict] = []
    list_device = _find_device(devices_raw, device_id)
    if list_device is None:
        warnings.append({
            "code": "DEVICES_LIST_MISSING_DEVICE",
            "message": f"/api/v1/devices 中未列出 {device_id!r}，本次以 /workspace 快照为准",
        })
    else:
        for field in ("session_id", "active_index", "build_id"):
            if list_device.get(field) != ws_device.get(field):
                warnings.append({
                    "code": "DEVICES_WORKSPACE_MISMATCH",
                    "message": f"/devices 与 /workspace 的 {field} 不一致，本次以 /workspace 为准",
                    "field": field,
                    "devices_value": list_device.get(field),
                    "workspace_value": ws_device.get(field),
                })
    if ws_device.get("online") is False:
        warnings.append({
            "code": "DEVICE_OFFLINE",
            "message": "目标设备当前离线；授权绑定当前会话，离线期间无法写入，重连换会话后需重新生成",
        })
    selected = workspace.get("selected")
    if selected != device_id:
        warnings.append({
            "code": "DEVICE_NOT_SELECTED",
            "message": f"当前工作区选中的是 {selected!r}，不是 {device_id!r}；"
                       "MCP 写入要求目标设备已选中",
            "selected": selected,
        })

    session_id = ws_device.get("session_id")
    if not isinstance(session_id, str) or not session_id.strip():
        raise GrantError(
            "DEVICE_SESSION_MISSING",
            f"设备 {device_id!r} 没有可用 session_id（离线或尚未握手）；无法生成绑定当前会话的授权",
            exit_code=EXIT_CONFLICT,
            details={"device_id": device_id})
    session_id = session_id.strip()

    active_index = ws_device.get("active_index")
    if not isinstance(active_index, str) or not active_index.strip():
        raise GrantError(
            "INDEX_NOT_FOUND",
            f"设备 {device_id!r} 没有活动索引 active_index；请先绑定固件索引",
            exit_code=EXIT_NOT_FOUND,
            details={"device_id": device_id})
    active_index = active_index.strip()

    index = gateway_get(
        client,
        "/api/v1/indexes/" + urlparse.quote(active_index, safe=""),
        not_found_code="INDEX_NOT_FOUND",
        not_found_message=f"找不到固件索引 {active_index}（设备当前 active_index）",
    )
    if not isinstance(index, dict):
        raise GrantError("GATEWAY_PROTOCOL_ERROR",
                         "网关索引返回格式不符合预期（应为对象）", exit_code=EXIT_ERROR)
    returned_digest = index.get("digest")
    if isinstance(returned_digest, str) and returned_digest and returned_digest != active_index:
        raise GrantError(
            "INDEX_MISMATCH",
            f"索引接口返回 digest {returned_digest!r} 与设备 active_index {active_index!r} 不一致",
            exit_code=EXIT_CONFLICT,
            details={"device_id": device_id, "active_index": active_index,
                     "returned_digest": returned_digest})
    device_build = ws_device.get("build_id")
    index_build = index.get("build_id")
    if (isinstance(device_build, str) and device_build.strip()
            and isinstance(index_build, str) and index_build.strip()
            and device_build.strip() != index_build.strip()):
        raise GrantError(
            "INDEX_MISMATCH",
            f"设备 build_id {device_build!r} 与索引 build_id {index_build!r} 不一致；"
            "可能是旧索引/混合 AXF，请先重新绑定正确索引",
            exit_code=EXIT_CONFLICT,
            details={"device_id": device_id, "device_build_id": device_build,
                     "index_build_id": index_build, "index_digest": active_index})
    if isinstance(device_build, str) and device_build.strip():
        build_id = device_build.strip()
    elif isinstance(index_build, str) and index_build.strip():
        build_id = index_build.strip()
    else:
        raise GrantError(
            "BUILD_ID_MISSING",
            "设备与索引都没有 build_id，无法生成完整授权",
            exit_code=EXIT_CONFLICT,
            details={"device_id": device_id, "index_digest": active_index})

    resolved = resolve_index_variables(index, active_index, variable_requests)
    return {
        "device_id": device_id,
        "session_id": session_id,
        "index_digest": active_index,
        "build_id": build_id,
        "resolved_variables": resolved,
        "warnings": warnings,
    }


# ---------------------------------------------------------------------------
# Atomic file IO / permissions
# ---------------------------------------------------------------------------


def _permission_info() -> dict:
    return {
        "mode": "0600",
        "best_effort": True,
        "note": PERMISSION_NOTE,
    }


def _chmod_private(path: str | Path) -> bool:
    try:
        os.chmod(path, 0o600)
        return True
    except OSError:
        return False


def atomic_write_json(path: Path, document: Any) -> dict:
    """Write JSON atomically (temp file in same dir + fsync + os.replace)."""
    path = Path(path).expanduser()
    if path.exists() and path.is_dir():
        raise GrantError("OUTPUT_IS_DIRECTORY", f"输出路径是目录：{path}",
                         exit_code=EXIT_USAGE)
    try:
        parent = path.parent if str(path.parent) else Path(".")
        parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(document, ensure_ascii=False, indent=2) + "\n"
        fd, temp_name = tempfile.mkstemp(prefix=".mcp-grant-", suffix=".tmp",
                                         dir=str(parent))
    except OSError as exc:
        raise GrantError("FILE_WRITE_FAILED", f"无法准备写入 {path}：{exc}",
                         exit_code=EXIT_ERROR) from None
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        _chmod_private(temp_name)
        os.replace(temp_name, path)
        _chmod_private(path)
    except OSError as exc:
        try:
            os.unlink(temp_name)
        except OSError:
            pass
        raise GrantError("FILE_WRITE_FAILED", f"写入 {path} 失败：{exc}",
                         exit_code=EXIT_ERROR) from None
    except BaseException:
        try:
            os.unlink(temp_name)
        except OSError:
            pass
        raise
    return _permission_info()


def load_grant_document(path: Path) -> tuple[Any, list, str]:
    """Load single object / array / {"grants":[...]} preserving original shape."""
    path = Path(path).expanduser()
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise GrantError("GRANT_FILE_NOT_FOUND", f"授权文件不存在：{path}",
                         exit_code=EXIT_USAGE) from None
    except UnicodeDecodeError:
        raise GrantError("INVALID_GRANT_FILE", f"授权文件不是有效 UTF-8：{path}",
                         exit_code=EXIT_USAGE) from None
    except OSError as exc:
        raise GrantError("GRANT_FILE_UNREADABLE", f"授权文件不可读：{path}（{exc}）",
                         exit_code=EXIT_USAGE) from None
    try:
        document = json.loads(text)
    except ValueError as exc:
        raise GrantError("INVALID_GRANT_FILE", f"授权文件不是有效 JSON：{exc}",
                         exit_code=EXIT_USAGE) from None
    if isinstance(document, list):
        if not document:
            raise GrantError("INVALID_GRANT_FILE", "授权数组不能为空",
                             exit_code=EXIT_USAGE)
        return document, document, "list"
    if isinstance(document, dict):
        if "grants" in document:
            raw_grants = document.get("grants")
            if not isinstance(raw_grants, list) or not raw_grants:
                raise GrantError("INVALID_GRANT_FILE",
                                 '授权文件的 "grants" 必须是非空数组',
                                 exit_code=EXIT_USAGE)
            return document, raw_grants, "wrapper"
        return document, [document], "single"
    raise GrantError("INVALID_GRANT_FILE",
                     '授权文件必须是授权对象、授权数组或 {"grants":[...]}',
                     exit_code=EXIT_USAGE)


# ---------------------------------------------------------------------------
# create
# ---------------------------------------------------------------------------


def run_create(args: argparse.Namespace, *, env: Mapping[str, str],
               client: GatewayClient | None = None, now_ms: int | None = None,
               token: str = "") -> dict:
    if getattr(args, "allow_flash", False):
        raise GrantError(
            "FLASH_FORBIDDEN",
            "拒绝 --allow-flash：MCP 只写 RAM（persist 恒为 false），不发送 PERSIST，"
            "不开放 Flash 持久化授权。",
            exit_code=EXIT_USAGE)
    now = int(now_ms) if now_ms is not None else int(time.time() * 1000)
    out_arg = getattr(args, "out", None)
    dry_run = bool(getattr(args, "dry_run", False))
    if not dry_run and (not isinstance(out_arg, str) or not out_arg.strip()):
        raise GrantError("OUT_REQUIRED",
                         "create 需要 --out <授权文件路径>（--dry-run 可省略）",
                         exit_code=EXIT_USAGE)

    if getattr(args, "ttl_seconds", None) is not None and \
            getattr(args, "expires_at", None) is not None:
        raise GrantError("INVALID_ARGUMENT",
                         "--ttl-seconds 与 --expires-at 不能同时使用",
                         exit_code=EXIT_USAGE)
    if getattr(args, "ttl_seconds", None) is not None:
        ttl_seconds = _parse_int_arg(args.ttl_seconds, "ttl-seconds", 1, MAX_TTL_SECONDS)
        expires_at_ms = now + ttl_seconds * 1000
        if expires_at_ms > MAX_EPOCH_MS:
            raise GrantError("EXPIRES_AT_INVALID", "--ttl-seconds 结果超出时间范围",
                             exit_code=EXIT_USAGE)
    elif getattr(args, "expires_at", None) is not None:
        expires_at_ms = parse_epoch_ms_value(args.expires_at, field="--expires-at")
        if expires_at_ms <= now:
            raise GrantError(
                "EXPIRES_AT_INVALID",
                f"--expires-at 必须晚于当前时间（now={now} ms，得到 {expires_at_ms} ms，已过期）",
                exit_code=EXIT_USAGE,
                details={"expires_at": expires_at_ms, "now_ms": now})
    else:
        expires_at_ms = now + DEFAULT_TTL_SECONDS * 1000

    if getattr(args, "max_writes", None) is None:
        max_writes = DEFAULT_MAX_WRITES
    else:
        max_writes = _parse_int_arg(args.max_writes, "max-writes", 1, MAX_WRITES_LIMIT)

    raw_operator = getattr(args, "operator", None)
    operator = raw_operator if raw_operator is not None else _safe_getuser(env)
    if not isinstance(operator, str):
        raise GrantError("INVALID_OPERATOR", "--operator 必须是字符串", exit_code=EXIT_USAGE)
    operator = operator.strip()
    if (not operator or len(operator) > 100
            or any(ord(ch) < 0x20 for ch in operator)):
        raise GrantError("INVALID_OPERATOR",
                         "--operator 必须是 1–100 个可见字符的非空字符串",
                         exit_code=EXIT_USAGE)

    raw_grant_id = getattr(args, "grant_id", None)
    if raw_grant_id is not None:
        grant_id = raw_grant_id.strip() if isinstance(raw_grant_id, str) else ""
        if not GRANT_ID_RE.fullmatch(grant_id):
            raise GrantError(
                "INVALID_GRANT_ID",
                "--grant-id 只能包含字母、数字和 . _ : -，以字母数字开头且长度 ≤100",
                exit_code=EXIT_USAGE)
    else:
        grant_id = generate_grant_id(now)
        if not GRANT_ID_RE.fullmatch(grant_id):  # pragma: no cover - defensive
            raise GrantError("INVALID_GRANT_ID", "随机 grant_id 生成失败",
                             exit_code=EXIT_ERROR)

    note = getattr(args, "note", None)
    if note is None:
        note = DEFAULT_NOTE
    if not isinstance(note, str):
        raise GrantError("INVALID_ARGUMENT", "--note 必须是字符串", exit_code=EXIT_USAGE)

    variable_requests: list[tuple[str, str]] = []
    ordered_variables = getattr(args, "variables", None)
    if isinstance(ordered_variables, list) and ordered_variables:
        for source, raw_value in ordered_variables:
            kind = "name" if source == "name" else "key"
            for expanded in _expand_csv([raw_value]):
                variable_requests.append((kind, expanded))
    else:
        for name in _expand_csv(getattr(args, "variable_name", None)):
            variable_requests.append(("name", name))
        for key in _expand_csv(getattr(args, "var_key", None)):
            variable_requests.append(("key", key))
    if not variable_requests:
        raise GrantError("MISSING_VARIABLE",
                         "至少提供一个 --variable-name 或 --var-key",
                         exit_code=EXIT_USAGE)
    if len(variable_requests) > MAX_WRITE_VARIABLES * 2:
        # Cheap upper guard before any network call; exact limit is checked after
        # resolution/deduplication.
        raise GrantError("TOO_MANY_VARIABLES",
                         f"授权 variables 最多 {MAX_WRITE_VARIABLES} 个",
                         exit_code=EXIT_USAGE,
                         details={"limit": MAX_WRITE_VARIABLES})

    base_url = getattr(args, "base_url", None)
    if base_url is None:
        base_url = (env.get("SMARTCAR_MCP_BASE_URL") or env.get("HOST_URL")
                    or DEFAULT_BASE_URL)
    base_url = validate_base_url(base_url)
    ca_arg = getattr(args, "ca", None)
    if ca_arg is None:
        ca_arg = env.get("SMARTCAR_MCP_CA") or ""
    ca_path = ""
    if isinstance(ca_arg, str) and ca_arg.strip():
        ca_path = str(Path(ca_arg.strip()).expanduser())
        if not Path(ca_path).is_file():
            raise GrantError("CA_NOT_FOUND", f"CA 文件不存在：{ca_path}",
                             exit_code=EXIT_USAGE)
    raw_timeout = getattr(args, "timeout", None)
    if raw_timeout is None:
        raw_timeout = env.get("SMARTCAR_MCP_TIMEOUT") or "10"
    try:
        if isinstance(raw_timeout, bool):
            raise ValueError
        timeout = float(raw_timeout)
    except (TypeError, ValueError):
        raise GrantError("INVALID_TIMEOUT", "--timeout 必须是数字", exit_code=EXIT_USAGE) from None
    if not math.isfinite(timeout) or not 0 < timeout <= 120:
        raise GrantError("INVALID_TIMEOUT", "--timeout 必须在 0–120 秒之间",
                         exit_code=EXIT_USAGE)

    if client is None:
        client = UrllibGatewayClient(base_url, token=token, ca_file=ca_path,
                                     timeout=timeout)

    device_id = getattr(args, "device_id", None)
    resolved = resolve_grant_binding(client, device_id, variable_requests)
    grant = {
        "version": 1,
        "grant_id": grant_id,
        "operator": operator,
        "device_id": resolved["device_id"],
        "session_id": resolved["session_id"],
        "index_digest": resolved["index_digest"],
        "build_id": resolved["build_id"],
        "variables": [item["key"] for item in resolved["resolved_variables"]],
        "expires_at": expires_at_ms,
        "max_writes": max_writes,
        "allow_flash": False,
        "revoked": False,
        "note": note,
        "created_at": _iso(now),
    }
    validate_grant_entry(grant)  # strict self-check before any file write

    summary: dict[str, Any] = {
        "ok": True,
        "command": "create",
        "dry_run": dry_run,
        "written": False,
        "out": None if dry_run else str(Path(out_arg).expanduser()),
        "grant": grant,
        "resolved_variables": resolved["resolved_variables"],
        "warnings": resolved["warnings"],
        "permission": _permission_info(),
        "note": ("dry-run：仅打印摘要，未写入授权文件；"
                 "实际写入请去掉 --dry-run 并提供 --out。") if dry_run else None,
    }
    if dry_run:
        return summary
    permission = atomic_write_json(Path(out_arg).expanduser(), grant)
    summary["written"] = True
    summary["out"] = str(Path(out_arg).expanduser())
    summary["permission"] = permission
    summary["note"] = ("授权文件已生成；请用 status 检查并用 --write-auth 启动 MCP。"
                       "该工具不会自动调用 smartcar_write_parameters。")
    return summary


# ---------------------------------------------------------------------------
# revoke
# ---------------------------------------------------------------------------


def run_revoke(args: argparse.Namespace) -> dict:
    raw_grant_id = getattr(args, "grant_id", None)
    grant_id = raw_grant_id.strip() if isinstance(raw_grant_id, str) else ""
    if not grant_id:
        raise GrantError("INVALID_ARGUMENT", "--grant-id 不能为空", exit_code=EXIT_USAGE)
    path = Path(getattr(args, "file")).expanduser()
    document, raw_grants, shape = load_grant_document(path)
    matches = [
        index for index, item in enumerate(raw_grants)
        if isinstance(item, dict) and item.get("grant_id") == grant_id
    ]
    if not matches:
        available = [
            item.get("grant_id") for item in raw_grants
            if isinstance(item, dict) and isinstance(item.get("grant_id"), str)
        ]
        raise GrantError(
            "GRANT_NOT_FOUND",
            f"授权文件 {path} 中找不到 grant_id={grant_id!r}",
            exit_code=EXIT_NOT_FOUND,
            details={"grant_id": grant_id, "available_grant_ids": available})
    if len(matches) > 1:
        raise GrantError(
            "AMBIGUOUS_GRANT_ID",
            f"授权文件 {path} 中有多个重复的 grant_id={grant_id!r}；请人工检查文件",
            exit_code=EXIT_CONFLICT,
            details={"grant_id": grant_id, "matches": len(matches)})
    target = raw_grants[matches[0]]
    if not isinstance(target, dict):  # pragma: no cover - matches already filters dict
        raise GrantError("INVALID_GRANT", "目标授权不是 JSON 对象", exit_code=EXIT_USAGE)
    changed = target.get("revoked") is not True
    target["revoked"] = True
    permission = atomic_write_json(path, document)
    return {
        "ok": True,
        "command": "revoke",
        "file": str(path),
        "grant_id": grant_id,
        "revoked": True,
        "changed": bool(changed),
        "shape": shape,
        "permission": permission,
    }


# ---------------------------------------------------------------------------
# status (offline)
# ---------------------------------------------------------------------------


def _read_audit_summary(path: Path) -> dict:
    """Offline, read-only audit/ledger summary used by ``status --audit-log``."""
    summary: dict[str, Any] = {
        "ok": True,
        "error": None,
        "grants": {},
    }
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        text = ""
    except UnicodeDecodeError as exc:
        summary["ok"] = False
        summary["error"] = {"code": "AUDIT_CORRUPT",
                            "message": f"审计文件不是有效 UTF-8：{exc}"}
        return summary
    except OSError as exc:
        summary["ok"] = False
        summary["error"] = {"code": "AUDIT_UNAVAILABLE",
                            "message": f"审计文件不可读：{exc}"}
        return summary

    attempts: dict[str, list[str]] = {}
    attempt_grant: dict[str, str] = {}
    results: dict[str, tuple[str, str]] = {}
    halted: dict[str, tuple[str, str]] = {}
    last_state: dict[str, Any] = {}
    last_code: dict[str, str] = {}
    error = None
    for line_no, line in enumerate(text.splitlines(), 1):
        if not line.strip():
            continue
        try:
            entry = json.loads(line)
        except ValueError as exc:
            error = {"code": "AUDIT_CORRUPT",
                     "message": f"审计文件第 {line_no} 行不是有效 JSON：{exc}",
                     "line": line_no}
            break
        if not isinstance(entry, dict):
            error = {"code": "AUDIT_CORRUPT",
                     "message": f"审计文件第 {line_no} 行不是 JSON 对象",
                     "line": line_no}
            break
        kind = entry.get("type")
        if kind not in {"write_attempt", "write_result", "write_denied", "write_halted"}:
            error = {"code": "AUDIT_CORRUPT",
                     "message": f"审计文件第 {line_no} 行 type 未知/缺失：{kind!r}",
                     "line": line_no}
            break
        if kind == "write_attempt":
            gid = entry.get("grant_id")
            aid = entry.get("attempt_id")
            if not isinstance(gid, str) or not gid or not isinstance(aid, str) or not aid:
                error = {"code": "AUDIT_CORRUPT",
                         "message": f"审计文件第 {line_no} 行缺少 grant_id/attempt_id",
                         "line": line_no}
                break
            if aid in attempt_grant:
                error = {"code": "AUDIT_CORRUPT",
                         "message": f"审计文件第 {line_no} 行 attempt_id 重复",
                         "line": line_no}
                break
            attempt_grant[aid] = gid
            attempts.setdefault(gid, []).append(aid)
        elif kind == "write_result":
            gid = entry.get("grant_id")
            aid = entry.get("attempt_id")
            state = entry.get("state")
            if (not isinstance(gid, str) or not gid or not isinstance(aid, str)
                    or not aid or state not in {"verified", "failed", "unknown"}):
                error = {"code": "AUDIT_CORRUPT",
                         "message": f"审计文件第 {line_no} 行 write_result 缺字段/state 无效",
                         "line": line_no}
                break
            if attempt_grant.get(aid) != gid:
                error = {"code": "AUDIT_CORRUPT",
                         "message": f"审计文件第 {line_no} 行 write_result 是孤立或 grant 不一致",
                         "line": line_no}
                break
            if aid in results:
                error = {"code": "AUDIT_CORRUPT",
                         "message": f"审计文件第 {line_no} 行 write_result 重复",
                         "line": line_no}
                break
            results[aid] = (gid, state)
            last_state[gid] = state
            last_code[gid] = str(entry.get("code") or "")
            if state != "verified":
                halted[gid] = ("write_failed", f"write_result state={state}")
        elif kind == "write_halted":
            gid = entry.get("grant_id")
            if not isinstance(gid, str) or not gid:
                error = {"code": "AUDIT_CORRUPT",
                         "message": f"审计文件第 {line_no} 行 write_halted 缺少 grant_id",
                         "line": line_no}
                break
            reason = str(entry.get("halt_reason") or entry.get("message") or "")
            halted.setdefault(gid, ("explicit_halt", reason))
            last_state[gid] = "halted"
            last_code[gid] = str(entry.get("code") or "")
        else:  # write_denied
            gid = entry.get("grant_id")
            if not isinstance(gid, str) or not gid:
                error = {"code": "AUDIT_CORRUPT",
                         "message": f"审计文件第 {line_no} 行 write_denied 缺少 grant_id",
                         "line": line_no}
                break
            last_code[gid] = str(entry.get("code") or "")
    if error is not None:
        summary["ok"] = False
        summary["error"] = error
        return summary
    for aid, gid in attempt_grant.items():
        if aid not in results:
            halted[gid] = ("missing_result", f"attempt {aid} 缺少对应 write_result")
            last_state.setdefault(gid, None)
    for gid, ids in attempts.items():
        halt_info = halted.get(gid)
        summary["grants"][gid] = {
            "attempts": len(ids),
            "halted": halt_info is not None,
            "halted_by": halt_info[0] if halt_info else "",
            "halt_reason": halt_info[1] if halt_info else "",
            "last_state": last_state.get(gid),
            "last_code": last_code.get(gid, ""),
        }
    return summary


def _read_ledger_summary(path: Path) -> dict:
    summary: dict[str, Any] = {"ok": True, "error": None, "grants": {}}
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return summary
    except UnicodeDecodeError as exc:
        summary["ok"] = False
        summary["error"] = {"code": "LEDGER_CORRUPT",
                            "message": f"消费账本不是有效 UTF-8：{exc}"}
        return summary
    except OSError as exc:
        summary["ok"] = False
        summary["error"] = {"code": "LEDGER_UNAVAILABLE",
                            "message": f"消费账本不可读：{exc}"}
        return summary
    try:
        document = json.loads(text)
    except ValueError as exc:
        summary["ok"] = False
        summary["error"] = {"code": "LEDGER_CORRUPT",
                            "message": f"消费账本不是有效 JSON：{exc}"}
        return summary
    if (not isinstance(document, dict) or document.get("version") != 1
            or not isinstance(document.get("grants"), dict)):
        summary["ok"] = False
        summary["error"] = {"code": "LEDGER_CORRUPT",
                            "message": "消费账本结构不符合预期"}
        return summary
    for gid, entry in document["grants"].items():
        if not isinstance(gid, str) or not isinstance(entry, dict):
            summary["ok"] = False
            summary["error"] = {"code": "LEDGER_CORRUPT",
                                "message": "消费账本 grants 条目结构不符合预期"}
            return summary
        consumed = entry.get("consumed", 0)
        if type(consumed) is not int or consumed < 0:
            summary["ok"] = False
            summary["error"] = {"code": "LEDGER_CORRUPT",
                                "message": f"消费账本 {gid} consumed 无效"}
            return summary
        summary["grants"][gid] = {
            "consumed": consumed,
            "halted": bool(entry.get("halted")),
            "halted_by": str(entry.get("halted_by") or ""),
            "halt_reason": str(entry.get("halt_reason") or ""),
        }
    return summary


def run_status(args: argparse.Namespace, *, now_ms: int | None = None) -> dict:
    now = int(now_ms) if now_ms is not None else int(time.time() * 1000)
    path = Path(getattr(args, "file")).expanduser()
    _document, raw_grants, shape = load_grant_document(path)

    audit_path: Path | None = None
    audit_info: dict | None = None
    ledger_info: dict | None = None
    if getattr(args, "audit_log", None):
        audit_path = Path(args.audit_log).expanduser()
        audit_info = _read_audit_summary(audit_path)
        ledger_info = _read_ledger_summary(Path(str(audit_path) + ".consumed.json"))

    grants: list[dict] = []
    for raw in raw_grants:
        normalized = validate_grant_entry(raw)
        used = 0
        halted = False
        halted_by = ""
        halt_reason = ""
        last_state = None
        last_code = ""
        audit_ok = True
        audit_error = None
        ledger_ok = True
        ledger_error = None
        ledger_mismatch = False
        ledger_consumed = 0
        if audit_info is not None and ledger_info is not None:
            if not audit_info["ok"]:
                audit_ok = False
                audit_error = audit_info["error"]
                halted = True
                halted_by = "audit_error"
                halt_reason = str((audit_error or {}).get("message") or "")
            grant_audit = audit_info["grants"].get(normalized["grant_id"], {})
            if grant_audit:
                used = max(used, int(grant_audit.get("attempts", 0)))
                if grant_audit.get("halted"):
                    halted = True
                    if not halted_by:
                        halted_by = str(grant_audit.get("halted_by") or "audit_error")
                        halt_reason = str(grant_audit.get("halt_reason") or "")
                last_state = grant_audit.get("last_state")
                last_code = str(grant_audit.get("last_code") or "")
            if not ledger_info["ok"]:
                ledger_ok = False
                ledger_error = ledger_info["error"]
                halted = True
                if not halted_by or halted_by == "audit_error":
                    halted_by = "ledger_error"
                    halt_reason = str((ledger_error or {}).get("message") or "")
            grant_ledger = ledger_info["grants"].get(normalized["grant_id"], {})
            if grant_ledger:
                ledger_consumed = int(grant_ledger.get("consumed", 0))
                used = max(used, ledger_consumed)
                if grant_ledger.get("halted"):
                    halted = True
                    if not halted_by:
                        halted_by = str(grant_ledger.get("halted_by") or "ledger_halt")
                        halt_reason = str(grant_ledger.get("halt_reason") or "")
                if ledger_consumed > int(grant_audit.get("attempts", 0)):
                    ledger_mismatch = True
                    halted = True
                    halted_by = "audit_history_lost"
                    halt_reason = (
                        f"消费账本 consumed={ledger_consumed} 大于审计 attempts="
                        f"{int(grant_audit.get('attempts', 0))}；审计历史可能丢失")
        expired = normalized["expires_at_ms"] <= now
        exhausted = used >= normalized["max_writes"]
        active = (not normalized["revoked"] and not expired and not halted
                  and not exhausted)
        if active:
            state = "active"
        elif normalized["revoked"]:
            state = "revoked"
        elif expired:
            state = "expired"
        elif halted:
            state = "halted"
        else:
            state = "exhausted"
        grants.append({
            "grant_id": normalized["grant_id"],
            "operator": normalized["operator"],
            "device_id": normalized["device_id"],
            "session_id": normalized["session_id"],
            "index_digest": normalized["index_digest"],
            "build_id": normalized["build_id"],
            "variables": list(normalized["variables"]),
            "expires_at": normalized["expires_at_ms"],
            "expires_at_iso": _iso(normalized["expires_at_ms"]),
            "expired": expired,
            "expires_in_ms": max(0, normalized["expires_at_ms"] - now),
            "max_writes": normalized["max_writes"],
            "used_writes": used,
            "remaining_writes": max(0, normalized["max_writes"] - used),
            "revoked": normalized["revoked"],
            "allow_flash": False,
            "halted": halted,
            "halted_by": halted_by,
            "halt_reason": halt_reason,
            "last_state": last_state,
            "last_code": last_code,
            "state": state,
            "active": active,
            "note": raw.get("note"),
            "created_at": raw.get("created_at"),
            "audit_ok": audit_ok,
            "audit_error": audit_error,
            "ledger_ok": ledger_ok,
            "ledger_error": ledger_error,
            "ledger_consumed": ledger_consumed,
            "ledger_mismatch": ledger_mismatch,
        })

    target = getattr(args, "grant_id", None)
    if target is not None:
        target_id = target.strip() if isinstance(target, str) else ""
        if not target_id:
            raise GrantError("INVALID_ARGUMENT", "--grant-id 不能为空", exit_code=EXIT_USAGE)
        filtered = [item for item in grants if item["grant_id"] == target_id]
        if not filtered:
            raise GrantError(
                "GRANT_NOT_FOUND",
                f"授权文件 {path} 中找不到 grant_id={target_id!r}",
                exit_code=EXIT_NOT_FOUND,
                details={"grant_id": target_id,
                         "available_grant_ids": [item["grant_id"] for item in grants]})
        if len(filtered) > 1:
            raise GrantError(
                "AMBIGUOUS_GRANT_ID",
                f"授权文件 {path} 中有多个重复的 grant_id={target_id!r}",
                exit_code=EXIT_CONFLICT,
                details={"grant_id": target_id, "matches": len(filtered)})
        grants = filtered

    result: dict[str, Any] = {
        "ok": True,
        "command": "status",
        "file": str(path),
        "shape": shape,
        "now_ms": now,
        "count": len(grants),
        "grants": grants,
    }
    if audit_info is not None and ledger_info is not None and audit_path is not None:
        result["audit_checked"] = True
        result["audit_log"] = str(audit_path)
        result["ledger_log"] = str(audit_path) + ".consumed.json"
        result["audit_ok"] = bool(audit_info["ok"] and ledger_info["ok"]
                                  and not any(item["ledger_mismatch"] for item in grants))
        result["audit_error"] = audit_info["error"] or ledger_info["error"]
        result["ledger_ok"] = bool(ledger_info["ok"]
                                   and not any(item["ledger_mismatch"] for item in grants))
        result["ledger_error"] = ledger_info["error"]
    else:
        result["audit_checked"] = False
        result["audit_ok"] = None
        result["note"] = (
            "未提供 --audit-log：used_writes 按 0 计，remaining_writes 仅等于 max_writes；"
            "实际已用/锁定状态请以 MCP smartcar_write_authorization_status 或 "
            "status --audit-log 为准。")
    return result


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


class _ArgumentParser(argparse.ArgumentParser):
    def error(self, message: str):  # noqa: ANN001
        raise GrantError("USAGE", message, exit_code=EXIT_USAGE)


class _VariableAction(argparse.Action):
    """Append ``(source, raw_value)`` preserving CLI order across both flags."""

    def __init__(self, option_strings, dest, *, source: str, **kwargs):
        self.source = source
        super().__init__(option_strings, dest, **kwargs)

    def __call__(self, parser, namespace, values, option_string=None):
        current = getattr(namespace, self.dest, None)
        if not isinstance(current, list):
            current = []
        current.append((self.source, values))
        setattr(namespace, self.dest, current)


def build_parser() -> argparse.ArgumentParser:
    parser = _ArgumentParser(
        prog="python tools/mcp_grant.py",
        description="SmartCar Debug MCP 写入授权文件工具（只读查询网关、生成/撤销/查看 grant；"
                    "不调用写参数，不发送 PERSIST/Flash）。",
        epilog=(
            "退出码：0 成功；1 运行时/网关/文件错误；2 参数/配置/授权校验错误（含 --allow-flash 拒绝）；"
            "3 找不到设备/索引/变量/grant_id；4 冲突（变量名歧义/不可写/索引不匹配/重复 grant_id）。"
            "token 只从 --token-file 或环境变量 SMARTCAR_MCP_TOKEN/TOKEN 读取，不打印。"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {VERSION}")
    sub = parser.add_subparsers(dest="command", required=True,
                                parser_class=_ArgumentParser)

    create = sub.add_parser(
        "create",
        help="查询网关并生成授权 JSON（或 --dry-run 打印脱敏摘要）",
        description="只读查询 /devices + /workspace + /indexes/{active_index}，解析变量名/稳定 key，"
                    "绑定最新 session/index/build 并生成严格 grant JSON。",
        epilog=(
            "示例：python tools/mcp_grant.py create --device-id <DEVICE_ID> "
            "--variable-name <VARIABLE_NAME> --operator <OPERATOR> --max-writes 1 "
            "--ttl-seconds 300 --out <GRANT_FILE> [--dry-run]"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    create.add_argument("--base-url", default=None,
                        help=f"网关根地址；默认 env SMARTCAR_MCP_BASE_URL/HOST_URL 或 {DEFAULT_BASE_URL}")
    create.add_argument("--ca", default=None,
                        help="HTTPS 私有 CA 文件路径；默认 env SMARTCAR_MCP_CA")
    create.add_argument("--token-file", default=None,
                        help="Bearer token 文件（单行）；不提供时读 env SMARTCAR_MCP_TOKEN/TOKEN")
    create.add_argument("--timeout", default=None,
                        help="HTTP 超时秒数；默认 env SMARTCAR_MCP_TIMEOUT 或 10")
    create.add_argument("--device-id", required=True, metavar="ID",
                        help="目标网关设备键（Host 远端 edge-…；直连 Edge serial-…）")
    create.add_argument("--variable-name", action=_VariableAction, source="name",
                        dest="variables", default=None, metavar="NAME",
                        help="按变量名精确解析稳定 key；可重复或用逗号分隔")
    create.add_argument("--var-key", action=_VariableAction, source="key",
                        dest="variables", default=None, metavar="KEY",
                        help="直接指定变量稳定 key；可重复或用逗号分隔")
    time_group = create.add_mutually_exclusive_group()
    time_group.add_argument("--ttl-seconds", default=None, metavar="SECONDS",
                            help=f"有效期秒数（默认 {DEFAULT_TTL_SECONDS}，与 --expires-at 二选一）")
    time_group.add_argument("--expires-at", default=None, metavar="EPOCH_MS|ISO8601",
                            help="绝对过期时间：epoch 毫秒或带时区 ISO 8601（必须晚于当前时间）")
    create.add_argument("--max-writes", default=None, metavar="N",
                        help=f"最大写入尝试次数 1–{MAX_WRITES_LIMIT}（默认 {DEFAULT_MAX_WRITES}）")
    create.add_argument("--operator", default=None, metavar="NAME",
                        help="操作者（写入审计）；默认 env SMARTCAR_MCP_OPERATOR 或当前系统用户")
    create.add_argument("--grant-id", default=None, metavar="ID",
                        help="授权 ID；默认安全随机生成（每次授权应唯一）")
    create.add_argument("--note", default=None, help="授权备注")
    create.add_argument("--allow-flash", action="store_true",
                        help="始终拒绝：MCP 仅写 RAM（persist=false），不开放 Flash 持久化")
    create.add_argument("--out", default=None, metavar="FILE",
                        help="输出授权 JSON 路径（非 --dry-run 时必填，原子写并尽力设 0600）")
    create.add_argument("--dry-run", action="store_true",
                        help="只读：不写文件，只在 stdout 打印脱敏摘要供人工核对")

    revoke = sub.add_parser(
        "revoke",
        help="将授权文件中的指定 grant_id 设为 revoked=true（原子写）",
        description="本地离线操作：读取授权文件，将匹配 grant_id 的 revoked 改为 true 并原子写回。",
    )
    revoke.add_argument("--file", required=True, metavar="FILE", help="授权 JSON 文件路径")
    revoke.add_argument("--grant-id", required=True, metavar="ID", help="要撤销的 grant_id")

    status = sub.add_parser(
        "status",
        help="离线查看授权状态（剩余/过期/revoked/ halted），不联网",
        description="本地离线查看授权文件；可指定 --audit-log 读取审计 JSONL 与 "
                    ".consumed.json 账本以计算已用/剩余次数和锁定状态。",
    )
    status.add_argument("--file", required=True, metavar="FILE", help="授权 JSON 文件路径")
    status.add_argument("--grant-id", default=None, metavar="ID", help="可选：只显示指定 grant_id")
    status.add_argument("--audit-log", default=None, metavar="FILE",
                        help="可选：MCP 审计 JSONL 路径（离线只读；同时读取旁边的 .consumed.json）")
    return parser


def _print_json(payload: Any, stream: Any) -> None:
    stream.write(json.dumps(payload, ensure_ascii=False, indent=2, default=str) + "\n")
    stream.flush()


def main(argv: list[str] | None = None, *, stdout: Any = None, stderr: Any = None,
         env: Mapping[str, str] | None = None, client: GatewayClient | None = None,
         now_ms: int | None = None) -> int:
    out_stream = stdout if stdout is not None else sys.stdout
    err_stream = stderr if stderr is not None else sys.stderr
    env_map = os.environ if env is None else env
    token = ""
    try:
        parser = build_parser()
        args = parser.parse_args(argv)
        if args.command == "create":
            if getattr(args, "allow_flash", False):
                raise GrantError(
                    "FLASH_FORBIDDEN",
                    "拒绝 --allow-flash：MCP 只写 RAM（persist 恒为 false），不发送 PERSIST，"
                    "不开放 Flash 持久化授权。",
                    exit_code=EXIT_USAGE)
            token = load_token(getattr(args, "token_file", None), env_map)
            summary = run_create(args, env=env_map, client=client,
                                 now_ms=now_ms, token=token)
            _print_json(redact_obj(summary, (token,)), out_stream)
            return EXIT_OK
        if args.command == "revoke":
            summary = run_revoke(args)
            _print_json(redact_obj(summary, (token,)), out_stream)
            return EXIT_OK
        if args.command == "status":
            summary = run_status(args, now_ms=now_ms)
            _print_json(redact_obj(summary, (token,)), out_stream)
            return EXIT_OK
        raise GrantError("USAGE", f"未知子命令：{args.command}", exit_code=EXIT_USAGE)
    except GrantError as exc:
        _print_json(redact_obj(exc.as_dict(), (token,)), err_stream)
        return exc.exit_code
    except KeyboardInterrupt:
        _print_json({"ok": False, "error": {"code": "INTERRUPTED", "message": "已中断"}},
                    err_stream)
        return EXIT_INTERRUPTED
    except SystemExit as exc:  # --help / --version
        code = exc.code
        if isinstance(code, int):
            return code
        return EXIT_OK if code is None else EXIT_ERROR
    except Exception as exc:  # noqa: BLE001 - keep CLI output structured/redacted
        payload = {"ok": False, "error": {
            "code": "INTERNAL_ERROR",
            "message": redact_text(f"{type(exc).__name__}: {exc}", (token,)),
        }}
        _print_json(payload, err_stream)
        return EXIT_ERROR


if __name__ == "__main__":
    sys.exit(main())
