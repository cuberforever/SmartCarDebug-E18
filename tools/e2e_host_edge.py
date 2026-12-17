#!/usr/bin/env python3
"""One-command, read-only/short-record Host -> Edge E2E smoke test.

Run from the repository root with Python 3.11+ and the project's runtime
dependencies installed:

    python tools/e2e_host_edge.py \
        --edge https://192.168.10.152:8765 \
        --ca _local/pki/ca.crt \
        --token-file _local/pki/pc-host.token

The script starts a fresh Host from this source tree in-process with FastAPI
``TestClient`` and a temporary data directory.  It joins the real Edge over
HTTPS using the supplied CA/token, selects the remote vehicle and verifies the
Host health/devices/workspace/demand/latest endpoints plus Host -> Edge history.
A 3-5 second recording is only created when ``--record-seconds`` is given.  In
that mode the script temporarily subscribes two readable index variables via
``watch_temporary`` (never editing schemes/watch/plots), renews and releases
them, and stops the recording on every error path once it has started.

The script never calls the parameter-write, Flash, connect, reconnect, control
or MCP write endpoints.  The token is read into memory and is never printed.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import secrets
import sys
import tempfile
import time
import uuid
import warnings
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit

REPO_ROOT = Path(__file__).resolve().parents[1]
GATEWAY_DIR = REPO_ROOT / "gateway"
DEFAULT_EDGE = "https://192.168.10.152:8765"
DEFAULT_CA = "_local/pki/ca.crt"
DEFAULT_TOKEN_FILE = "_local/pki/pc-host.token"
DEFAULT_ALIAS = "e2e-harness"
DEFAULT_WAIT_SECONDS = 12.0
EDGE_PREFLIGHT_TIMEOUT = 10.0
MIN_RECORD_SECONDS = 3.0
MAX_RECORD_SECONDS = 5.0
TEMP_WATCH_PERIOD_MS = 100
TEMP_WATCH_RENEW_INTERVAL = 4.0
PREFERRED_TEMP_WATCH_NAMES = (
    "s_now", "clock_last", "active_count", "revision", "sequence", "generation",
    "stats.sent", "stats.formatted", "s_last_command", "epoch",
)
MAX_RESPONSE_CHARS = 1800
CLIENT_ID = "e2e-host-edge"
REDACTED = "<redacted>"
SENSITIVE_KEYS = {"token", "password", "authorization", "secret", "access_token"}


class HarnessFailure(Exception):
    """A failure with enough context to identify the phase, request and reply."""

    def __init__(self, phase: str, message: str, *, request: Any = None, response: Any = None):
        super().__init__(message)
        self.phase = phase
        self.message = message
        self.request = request
        self.response = response

    def as_dict(self) -> dict[str, Any]:
        return {
            "phase": self.phase,
            "message": self.message,
            "request": self.request,
            "response": self.response,
        }


class _StopRefused(Exception):
    """Internal signal: the ownership guard refused to send record_stop."""

    def __init__(self, verdict: dict[str, Any]):
        super().__init__(verdict.get("code"))
        self.verdict = verdict


class RunState:
    """Track the active phase and last request/response for failure reporting."""

    def __init__(self):
        self.phase = "start"
        self.last_request: Any = None
        self.last_response: Any = None


# ---------------------------------------------------------------------------
# Pure helpers (covered by tests/test_e2e_harness.py; no board/network access)
# ---------------------------------------------------------------------------


def normalize_edge_endpoint(raw: str) -> str:
    """Validate and canonicalize the direct HTTPS Edge endpoint."""

    if not isinstance(raw, str) or not raw.strip():
        raise ValueError("--edge 不能为空")
    value = raw.strip()
    if any(ch.isspace() for ch in value):
        raise ValueError("--edge 不能包含空白字符")
    parts = urlsplit(value)
    if parts.scheme.lower() != "https":
        raise ValueError("--edge 必须使用 https://（不接受明文 HTTP）")
    if not parts.hostname:
        raise ValueError("--edge 缺少主机名或 IP")
    if parts.username is not None or parts.password is not None:
        raise ValueError("--edge 不能包含用户名或密码")
    try:
        port = parts.port
    except ValueError as exc:
        raise ValueError("--edge 端口无效") from exc
    if parts.path not in ("", "/") or parts.query or parts.fragment or "?" in value or "#" in value:
        raise ValueError("--edge 只能是 https://主机[:端口]，不能带路径、查询或片段")
    host = parts.hostname
    netloc = f"[{host}]" if ":" in host else host
    if port is not None:
        if not 1 <= port <= 65535:
            raise ValueError("--edge 端口须在 1–65535 之间")
        netloc += f":{port}"
    return f"https://{netloc}"


def validate_record_seconds(value: Any) -> float:
    """Return 0 for read-only, or a 3..5 second short-recording duration."""

    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("--record-seconds 必须是数字")
    seconds = float(value)
    if not math.isfinite(seconds):
        raise ValueError("--record-seconds 必须是有限数字")
    if seconds == 0:
        return 0.0
    if seconds < MIN_RECORD_SECONDS or seconds > MAX_RECORD_SECONDS:
        raise ValueError(
            "--record-seconds 只接受 0（默认只读）或 "
            f"{MIN_RECORD_SECONDS:g}–{MAX_RECORD_SECONDS:g} 秒短录制"
        )
    return seconds


def validate_positive_seconds(name: str, value: Any, *, maximum: float = 120.0) -> float:
    """Validate a positive timeout/wait argument (or return a clean error)."""

    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} 必须是数字")
    seconds = float(value)
    if not math.isfinite(seconds) or seconds <= 0 or seconds > maximum:
        raise ValueError(f"{name} 必须在 0–{maximum:g} 秒之间且大于 0")
    return seconds


def parse_token_text(text: str) -> str:
    """Extract a single-line bearer token without ever echoing its contents."""

    token = text.strip()
    if not token:
        raise ValueError("token 文件为空")
    if any(ch.isspace() for ch in token):
        raise ValueError("token 文件必须是单行凭据，不能包含内部空白或换行")
    if len(token) > 256:
        raise ValueError("token 超过 Edge 允许的 256 字符")
    if any(not 33 <= ord(ch) <= 126 for ch in token):
        raise ValueError("token 必须是可见 ASCII 单行凭据")
    return token


def redact_text(value: str, secret: str) -> str:
    if not isinstance(value, str) or not secret:
        return value
    return value.replace(secret, REDACTED)


def redact_value(value: Any, secret: str) -> Any:
    """Recursively redact a secret from strings and dict keys before output."""

    if not secret:
        return value
    if isinstance(value, str):
        return redact_text(value, secret)
    if isinstance(value, list):
        return [redact_value(item, secret) for item in value]
    if isinstance(value, tuple):
        return [redact_value(item, secret) for item in value]
    if isinstance(value, dict):
        return {redact_text(str(key), secret): redact_value(item, secret) for key, item in value.items()}
    return value


def bounded_value(value: Any, limit: int = MAX_RESPONSE_CHARS) -> Any:
    """Keep small JSON values intact and truncate large ones for the summary."""

    if value is None:
        return None
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
    if len(text) <= limit:
        return value
    return text[:limit] + f"...<truncated {len(text) - limit} chars>"


def sanitize_mapping(value: Any) -> Any:
    """Replace sensitive values in a request summary (the real request is not changed)."""

    if isinstance(value, dict):
        result = {}
        for key, item in value.items():
            if str(key).lower() in SENSITIVE_KEYS:
                result[key] = REDACTED
            else:
                result[key] = sanitize_mapping(item)
        return result
    if isinstance(value, list):
        return [sanitize_mapping(item) for item in value]
    return value


def request_record(method: str, path: str, params: dict[str, Any] | None = None,
                   body: Any = None) -> dict[str, Any]:
    record: dict[str, Any] = {"method": method.upper(), "path": path}
    if params:
        record["params"] = {key: value for key, value in params.items() if value is not None}
    if body is not None:
        record["body"] = sanitize_mapping(body)
    return record


def validate_edge_health(payload: Any, expected_edge_id: str = "") -> dict[str, Any]:
    """Verify that the HTTPS endpoint is a compatible, paired Edge."""

    if not isinstance(payload, dict):
        raise ValueError("Edge health 响应不是 JSON 对象")
    if payload.get("service") != "smartcar-debug":
        raise ValueError("目标不是 smartcar-debug 服务")
    if payload.get("api_version") != 1:
        raise ValueError("Edge API 版本不是 1")
    if payload.get("mode") != "edge":
        raise ValueError("目标不是 Edge 角色")
    if payload.get("mcu_handshake") != "v2-direct":
        raise ValueError("Edge 不支持 v2 直握手")
    edge_id = payload.get("edge_id")
    if not isinstance(edge_id, str) or not edge_id or len(edge_id) > 255:
        raise ValueError("Edge health 缺少有效的 edge_id")
    if expected_edge_id and edge_id != expected_edge_id:
        raise ValueError(f"Edge edge_id 不匹配：期望 {expected_edge_id!r}，实际 {edge_id!r}")
    if payload.get("paired") is not True:
        raise ValueError("token 未通过 Edge 配对校验（paired != true），请检查 --token-file")
    return {
        "edge_id": edge_id,
        "version": payload.get("version"),
        "paired": True,
        "tls": payload.get("tls"),
        "mcu_handshake": payload.get("mcu_handshake"),
    }


def remote_record_command(host_revision: Any, device: Any, action: str,
                          request_id: str, client_id: str = CLIENT_ID) -> dict[str, Any]:
    """Build a Host workspace command that reaches the selected Edge recorder."""

    if action not in {"record_start", "record_stop"}:
        raise ValueError("只允许生成 record_start/record_stop 命令")
    if isinstance(host_revision, bool) or not isinstance(host_revision, int) or host_revision < 0:
        raise ValueError("Host workspace revision 无效")
    if not isinstance(device, dict):
        raise ValueError("缺少已选远端设备")
    device_id = device.get("device_id")
    session_id = device.get("session_id")
    edge_revision = device.get("edge_revision")
    if not isinstance(device_id, str) or not device_id:
        raise ValueError("缺少 Host 侧设备标识")
    if not isinstance(session_id, str) or not session_id:
        raise ValueError("缺少远端会话标识，设备可能尚未就绪")
    if isinstance(edge_revision, bool) or not isinstance(edge_revision, int) or edge_revision < 0:
        raise ValueError("缺少 Edge workspace revision，无法安全提交短录制命令")
    if not all(isinstance(item, str) and 1 <= len(item) <= 100 for item in (request_id, client_id)):
        raise ValueError("命令 request_id/client_id 无效")
    return {
        "workspace_id": "default",
        "action": action,
        "device_id": device_id,
        "client_id": client_id,
        "request_id": request_id,
        "base_revision": host_revision,
        "session_id": session_id,
        "edge_revision": edge_revision,
    }


def session_variable_keys(session: Any) -> list[str]:
    """Return unique variable keys from a session list/detail object, in order."""

    variables = session.get("variables") if isinstance(session, dict) else None
    if not isinstance(variables, list):
        return []
    keys: list[str] = []
    for item in variables:
        if not isinstance(item, dict):
            continue
        key = item.get("key") or item.get("var_key")
        if isinstance(key, str) and key and key not in keys:
            keys.append(key)
    return keys


def choose_history_session(sessions: Any) -> dict[str, Any]:
    """Pick a completed, non-active session with samples and >=2 variables."""

    if not isinstance(sessions, list) or not sessions:
        raise ValueError("Edge 没有可用的历史录制会话")
    for session in sessions:
        if not isinstance(session, dict):
            continue
        if session.get("active") is True or session.get("incomplete") is True:
            continue
        if session.get("status") != "completed":
            continue
        samples = session.get("samples")
        if isinstance(samples, bool) or not isinstance(samples, int) or samples <= 0:
            continue
        if len(session_variable_keys(session)) < 2:
            continue
        segment_count = session.get("segment_count")
        if isinstance(segment_count, int) and not isinstance(segment_count, bool) and segment_count <= 0:
            continue
        return session
    raise ValueError(
        "没有找到同时满足 completed、非 active、samples>0、至少 2 个变量且有分段的历史会话；"
        "请先运行一次带 --record-seconds 的短录制"
    )


def validate_history_series(payload: Any, expected_keys: list[str] | tuple[str, ...]) -> dict[str, Any]:
    """Assert that a multi-variable history reply has exactly two expected series."""

    if not isinstance(expected_keys, (list, tuple)) or len(expected_keys) != 2:
        raise ValueError("多变量历史校验必须传入恰好两个 var_key")
    expected = list(expected_keys)
    if len(set(expected)) != 2 or not all(isinstance(key, str) and key for key in expected):
        raise ValueError("多变量历史校验的两个 var_key 必须唯一且非空")
    if not isinstance(payload, dict):
        raise ValueError("history samples 响应不是对象")
    series = payload.get("series")
    if not isinstance(series, list):
        raise ValueError("history samples 响应缺少 series 数组")
    if len(series) != 2:
        raise ValueError(f"期望返回 2 个 series，实际返回 {len(series)} 个")
    actual_keys: list[Any] = []
    series_summary: list[dict[str, Any]] = []
    for item in series:
        if not isinstance(item, dict):
            raise ValueError("series 项不是对象")
        actual_keys.append(item.get("var_key"))
        count = item.get("count")
        if isinstance(count, bool) or not isinstance(count, int) or count <= 0:
            raise ValueError(f"series {item.get('var_key')!r} 没有样本（count={count!r}）")
        fields = ("var_key", "name", "type_name", "count", "raw_count", "min", "max",
                  "mean", "first_us", "last_us", "gap_count", "missing_samples",
                  "downsampled")
        series_summary.append({key: item.get(key) for key in fields if key in item})
    if len(set(actual_keys)) != 2 or set(actual_keys) != set(expected):
        raise ValueError(f"series 的 var_key 不匹配：期望 {expected}，实际 {actual_keys}")
    samples = payload.get("samples")
    if not isinstance(samples, list):
        raise ValueError("history samples 响应缺少 samples 数组")
    if not samples:
        raise ValueError("history samples 的 samples 为空，但 series 声称 count > 0")
    sample_keys = sorted({item.get("var_key") for item in samples
                          if isinstance(item, dict) and isinstance(item.get("var_key"), str)})
    unexpected = [key for key in sample_keys if key not in expected]
    if unexpected:
        raise ValueError(f"samples 中出现未请求的 var_key：{unexpected}")

    def optional(key: str) -> Any:
        return payload.get(key)

    return {
        "session_id": samples[0].get("session_id") if samples and isinstance(samples[0], dict) else None,
        "requested_var_keys": expected,
        "series_count": len(series),
        "series": series_summary,
        "sample_rows": len(samples),
        "sample_var_keys": sample_keys,
        "total": optional("total"),
        "raw_total": optional("raw_total"),
        "page": optional("page"),
        "page_size": optional("page_size"),
        "has_more": optional("has_more"),
        "downsampled": optional("downsampled"),
        "gap_count": optional("gap_count"),
        "missing_samples": optional("missing_samples"),
        "incomplete": optional("incomplete"),
        "corrupt": optional("corrupt"),
    }


def choose_temporary_watch_variables(index_payload: Any, count: int = 2) -> list[dict[str, Any]]:
    """Choose readable scalar variables from the active index for temporary watch.

    The returned list contains only index metadata (never values/writes).  Known
    RAM telemetry counters are preferred when present; otherwise variables are
    chosen deterministically from the readable scalar RAM symbols.  Flash/text
    symbols and arrays/pointers are avoided so the temporary subscription only
    samples ordinary RW data.
    """

    if not isinstance(index_payload, dict) or not isinstance(index_payload.get("variables"), list):
        raise ValueError("活动索引缺少 variables 数组，无法选择临时监看变量")
    if isinstance(count, bool) or not isinstance(count, int) or count < 2:
        raise ValueError("至少需要选择两个临时监看变量")
    preferred = {name: order for order, name in enumerate(PREFERRED_TEMP_WATCH_NAMES)}
    ranked: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    seen: set[str] = set()
    for item in index_payload["variables"]:
        if not isinstance(item, dict) or item.get("readable") is not True:
            continue
        key = item.get("key")
        name = item.get("name")
        size = item.get("size")
        type_name = str(item.get("type_name") or "")
        section = str(item.get("section") or "")
        if not isinstance(key, str) or not key or key in seen:
            continue
        if not isinstance(name, str) or not name or "[" in name:
            continue
        if "*" in type_name or "(" in type_name:
            continue
        if isinstance(size, bool) or not isinstance(size, int) or not 1 <= size <= 8:
            continue
        if not section.startswith("RW"):
            continue
        seen.add(key)
        known_rank = preferred.get(name)
        rank = (
            0 if known_rank is not None else 1,
            known_rank if known_rank is not None else 0,
            name,
            key,
        )
        ranked.append((rank, {
            "var_key": key,
            "name": name,
            "type_name": item.get("type_name"),
            "size": size,
            "section": section,
            "writable": item.get("writable"),
            "selection": "preferred-counter" if known_rank is not None else "readable-rw-scalar",
        }))
    ranked.sort(key=lambda pair: pair[0])
    chosen = [item for _, item in ranked[:count]]
    if len(chosen) < count:
        raise ValueError(f"活动索引中可用的可读标量 RW 变量不足 {count} 个（仅找到 {len(chosen)} 个）")
    return chosen


def workspace_config_digest(snapshot: Any) -> str:
    """Digest non-recording workspace configuration for before/after comparison."""

    if not isinstance(snapshot, dict):
        raise ValueError("workspace snapshot 不是对象")
    fields = ("watch", "plots", "favorites", "active_scheme", "schemes", "groups_revision")
    canonical = json.dumps({field: snapshot.get(field) for field in fields},
                           ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                           default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def recorder_summary(state: Any) -> dict[str, Any]:
    """Keep only stable recorder-state fields for the JSON evidence."""

    if not isinstance(state, dict):
        return {"raw": bounded_value(state)}
    fields = ("active", "device_id", "session_id", "segments", "samples", "dropped",
              "gaps", "events", "origin", "reason", "indexed", "history_error")
    return {key: state.get(key) for key in fields if key in state}


# ---------------------------------------------------------------------------
# Recording ownership helpers (pure; covered by tests/test_e2e_harness.py)
# ---------------------------------------------------------------------------


RECORDING_OWNERSHIP_VERSION = 1


def start_failure_is_ambiguous(status: Any) -> bool:
    """Return True unless record_start was definitively rejected with a 4xx.

    Transport failures (``None``), 5xx and malformed 2xx answers cannot prove
    that Edge did not start a recording; 4xx answers are explicit rejections.
    """

    if isinstance(status, bool) or not isinstance(status, int):
        return True
    return not 400 <= status < 500


def record_start_claim(answer: Any, *, device_key: Any, device_session: Any,
                       client_id: Any, request_id: Any,
                       baseline_session: Any) -> dict[str, Any] | None:
    """Bind a confirmed record_start answer to this run's request/device session.

    A claim exists only when the response explicitly says ``active=true`` with
    a non-empty, new recording ``session_id`` and the command originator, Host
    device key and device (MCU) session used to build the start command are all
    valid.  A lost/ambiguous response, missing ids, a device mismatch, or the
    pre-start baseline session id is unowned and must never be auto-stopped.
    """

    if not isinstance(answer, dict) or answer.get("active") is not True:
        return None
    sid = answer.get("session_id")
    if not isinstance(sid, str) or not sid:
        return None
    if baseline_session is not None and not isinstance(baseline_session, str):
        return None
    if sid == baseline_session:
        return None
    if answer.get("device_id") not in (None, device_key):
        return None
    if not all(isinstance(item, str) and item
               for item in (device_key, device_session, client_id, request_id)):
        return None
    return {
        "version": RECORDING_OWNERSHIP_VERSION,
        "confirmed_active": True,
        "client_id": client_id,
        "request_id": request_id,
        "host_device_id": device_key,
        "device_session_id": device_session,
        "recording_session_id": sid,
        "baseline_session_id": baseline_session,
    }


def _is_confirmed_claim(claim: Any) -> bool:
    return (isinstance(claim, dict)
            and claim.get("version") == RECORDING_OWNERSHIP_VERSION
            and claim.get("confirmed_active") is True
            and all(isinstance(claim.get(field), str) and claim.get(field)
                    for field in ("client_id", "request_id", "host_device_id",
                                  "device_session_id", "recording_session_id")))


def recording_stop_verdict(claim: Any, workspace: Any, devices: Any,
                           key: Any) -> dict[str, Any]:
    """Decide whether an automatic record_stop is limited to this run's recording.

    Only ``decision="stop"`` with ``allowed=True`` permits the caller to send
    record_stop.  Everything else (unowned start, already inactive, replaced by
    another client, changed device/MCU session, unreadable state) is a
    non-destructive refusal/noop with an explicit machine-readable code.
    """

    def result(decision: str, allowed: bool, code: str, message: str,
               **extra: Any) -> dict[str, Any]:
        value = {"decision": decision, "allowed": allowed, "code": code, "message": message}
        value.update(extra)
        return value

    if not _is_confirmed_claim(claim):
        return result(
            "refused", False, "unowned",
            "没有本次 record_start 的确认归属（启动响应不确定或缺少 session_id），拒绝自动 record_stop",
        )
    if claim["client_id"] != CLIENT_ID:
        return result(
            "refused", False, "claim_originator_mismatch",
            f"录制归属的发起者 {claim['client_id']!r} 不是本脚本 {CLIENT_ID!r}；拒绝自动 record_stop",
        )
    if claim["host_device_id"] != key:
        return result(
            "refused", False, "claim_device_mismatch",
            f"录制归属绑定的设备 {claim['host_device_id']!r} 不是当前目标设备 {key!r}；"
            "拒绝自动 record_stop",
        )
    if not isinstance(workspace, dict) or workspace.get("type") != "snapshot":
        return result(
            "refused", False, "workspace_unavailable",
            "无法读取 Host workspace，不能确认当前录制归属，拒绝自动 record_stop",
        )
    expected_sid = claim["recording_session_id"]
    observed: dict[str, Any] = {
        "expected_recording_session_id": expected_sid,
        "expected_device_session_id": claim["device_session_id"],
    }
    recording = workspace.get("recording")
    if not isinstance(recording, dict):
        return result(
            "refused", False, "recording_state_missing",
            "Host workspace 缺少远端录制状态（recording），无法确认归属，拒绝自动 record_stop",
            **observed,
        )
    observed["observed_recording_active"] = recording.get("active")
    observed["observed_recording_session_id"] = recording.get("session_id")
    # Edge's recorder reports its own local device key here, which is not the
    # Host-side "edge-…" key; it is evidence only and never compared to ``key``.
    observed["observed_recording_device_id"] = recording.get("device_id")
    if recording.get("active") is not True:
        return result(
            "noop", False, "not_active",
            "录制已不是 active 状态，无需也不会发送 record_stop", **observed,
        )
    if recording.get("session_id") != expected_sid:
        return result(
            "refused", False, "recording_replaced",
            f"当前 active 录制 session_id={recording.get('session_id')!r} 与本次启动的 "
            f"{expected_sid!r} 不一致（已被其他客户端替换或录制已更换）；拒绝自动 record_stop",
            **observed,
        )
    if workspace.get("selected") != key:
        return result(
            "refused", False, "device_not_selected",
            f"Host 当前选中设备不是启动录制时的目标设备（selected={workspace.get('selected')!r}）；"
            "拒绝自动 record_stop",
            **observed,
        )
    device = _find_device(devices, key)
    if not isinstance(device, dict):
        return result(
            "refused", False, "device_missing",
            "devices 中找不到本次启动的目标设备，无法确认当前设备 session；拒绝自动 record_stop",
            **observed,
        )
    observed["observed_device_session_id"] = device.get("session_id")
    if not _device_ready(device):
        return result(
            "refused", False, "device_unavailable",
            "目标设备当前不在线或未就绪，无法确认并安全停止本次录制；拒绝自动 record_stop",
            **observed,
        )
    if device.get("session_id") != claim["device_session_id"]:
        return result(
            "refused", False, "device_session_changed",
            f"设备/MCU session 已从本次启动时的 {claim['device_session_id']!r} 变为 "
            f"{device.get('session_id')!r}；原录制归属失效，拒绝自动 record_stop",
            **observed,
        )
    return result(
        "stop", True, "owned_current_recording",
        "已确认当前 active 录制仍是本次启动的同一 recording session，且目标设备/MCU session 未变",
        **observed,
    )


# ---------------------------------------------------------------------------
# Runtime helpers (temporary Host + real Edge).  Recording-ownership/cleanup
# paths are exercised with in-memory fakes in tests/test_e2e_harness.py; real
# Host/Edge/network/serial runs remain outside the unit suite.
# ---------------------------------------------------------------------------


def _raise_failure(state: RunState, phase: str, message: str, *, request: Any = None,
                   response: Any = None) -> None:
    raise HarnessFailure(
        phase,
        message,
        request=request if request is not None else state.last_request,
        response=response if response is not None else state.last_response,
    )


def _resolve_input_path(raw: str) -> Path:
    path = Path(raw).expanduser()
    if path.is_absolute():
        return path
    cwd_path = (Path.cwd() / path).resolve()
    if cwd_path.exists():
        return cwd_path
    repo_path = (REPO_ROOT / path).resolve()
    return repo_path if repo_path.exists() else cwd_path


def _read_token(path: Path) -> str:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise HarnessFailure(
            "arguments",
            f"无法读取 token 文件：{path}（{type(exc).__name__}）",
            request={"method": "read", "path": str(path)},
            response=None,
        ) from exc
    try:
        return parse_token_text(text)
    except ValueError as exc:
        raise HarnessFailure(
            "arguments",
            str(exc),
            request={"method": "read", "path": str(path)},
            response=None,
        ) from exc


def _host_request(state: RunState, client: Any, method: str, path: str, *, phase: str,
                  params: dict[str, Any] | None = None, body: Any = None,
                  allowed: tuple[int, ...] = (200,)) -> tuple[int, Any]:
    """Call the temporary Host, preserving phase/request/response on every error."""

    state.phase = phase
    request = request_record(method, path, params=params, body=body)
    state.last_request = request
    try:
        # Starlette's TestClient does not implement httpx's per-request timeout;
        # its remote transport bounds Edge calls internally.
        response = client.request(method, path, params=params, json=body)
    except Exception as exc:  # TestClient/transport failure: no HTTP response exists
        detail = f"{type(exc).__name__}: {exc}"
        state.last_response = {"status": None, "body": detail}
        raise HarnessFailure(
            phase,
            f"请求临时 Host 失败：{detail}",
            request=request,
            response=state.last_response,
        ) from exc
    try:
        parsed = response.json()
        has_json = True
    except Exception:
        parsed = None
        has_json = False
    state.last_response = {
        "status": response.status_code,
        "body": bounded_value(parsed if has_json else response.text),
    }
    if response.status_code not in allowed:
        expected = allowed[0] if len(allowed) == 1 else list(allowed)
        raise HarnessFailure(
            phase,
            f"临时 Host 返回 HTTP {response.status_code}，期望 {expected}",
            request=request,
            response=state.last_response,
        )
    if not has_json:
        raise HarnessFailure(
            phase,
            f"临时 Host HTTP {response.status_code} 响应不是有效 JSON",
            request=request,
            response=state.last_response,
        )
    return response.status_code, parsed


def check_edge_preflight(state: RunState, edge: str, ca_path: Path, token: str,
                         expected_edge_id: str) -> dict[str, Any]:
    """Direct read-only HTTPS health check: validates CA, token and edge_id."""

    import httpx

    phase = "edge_preflight"
    state.phase = phase
    url = edge + "/api/v1/health"
    request = {"method": "GET", "path": url}
    state.last_request = request
    try:
        with httpx.Client(verify=str(ca_path), timeout=EDGE_PREFLIGHT_TIMEOUT, trust_env=False,
                          headers={"Authorization": f"Bearer {token}"}) as client:
            response = client.get(url)
    except Exception as exc:
        detail = f"{type(exc).__name__}: {exc}"
        state.last_response = {"status": None, "body": detail}
        raise HarnessFailure(
            phase,
            "无法通过 HTTPS/CA 连接 Edge；请核对直连 IP、端口与 --ca（"
            f"{detail}）",
            request=request,
            response=state.last_response,
        ) from exc
    try:
        payload = response.json()
        has_json = True
    except Exception:
        payload = None
        has_json = False
    state.last_response = {
        "status": response.status_code,
        "body": bounded_value(payload if has_json else response.text),
    }
    if response.status_code != 200:
        raise HarnessFailure(
            phase,
            f"Edge health 返回 HTTP {response.status_code}，期望 200",
            request=request,
            response=state.last_response,
        )
    if not has_json:
        raise HarnessFailure(
            phase,
            "Edge health 响应不是有效 JSON",
            request=request,
            response=state.last_response,
        )
    try:
        return validate_edge_health(payload, expected_edge_id)
    except ValueError as exc:
        raise HarnessFailure(
            phase,
            str(exc),
            request=request,
            response=state.last_response,
        ) from exc


def build_host_client(host_data_dir: Path, ca_path: Path, alias: str,
                      state: RunState) -> tuple[Any, dict[str, Any]]:
    """Create a fresh current-source Host app and its in-process TestClient."""

    state.phase = "host_start"
    warnings.filterwarnings(
        "ignore", message=r"Using `httpx` with `starlette\.testclient` is deprecated.*"
    )
    if str(GATEWAY_DIR) not in sys.path:
        sys.path.insert(0, str(GATEWAY_DIR))
    try:
        import smartcar_debug
        from fastapi.testclient import TestClient
        from smartcar_debug.app import create_app
        from smartcar_debug.settings import Settings

        module_file = Path(smartcar_debug.__file__).resolve()
        if GATEWAY_DIR.resolve() not in module_file.parents:
            raise RuntimeError(f"smartcar_debug 不是从当前源码树导入：{module_file}")
        settings = Settings(mode="host", data_dir=Path(host_data_dir), remote_ca=str(ca_path),
                            name=alias, demo=False)
        app = create_app(settings)
        try:
            module_label = str(module_file.parent.relative_to(REPO_ROOT))
        except ValueError:
            module_label = str(module_file.parent)
        info = {
            "mode": "host",
            "transport": "in-process FastAPI TestClient",
            "source_module": module_label,
            "source_version": getattr(smartcar_debug, "__version__", None),
            "data_dir": "<temporary, removed after run>",
        }
        return TestClient(app, raise_server_exceptions=False), info
    except HarnessFailure:
        raise
    except Exception as exc:
        raise HarnessFailure(
            "host_start",
            f"启动临时 Host 失败：{type(exc).__name__}: {exc}",
            request={"method": "start", "path": "in-process TestClient"},
            response=None,
        ) from exc


def _join_edge(state: RunState, client: Any, edge: str, edge_id: str, alias: str,
               token: str, checks: dict[str, Any]) -> tuple[str, int]:
    phase = "join_edge"
    body = {"endpoint": edge, "edge_id": edge_id, "alias": alias, "token": token}
    _, joined = _host_request(state, client, "POST", "/api/v1/edges", phase=phase, body=body)
    if not isinstance(joined, dict):
        _raise_failure(state, phase, "Host 加入 Edge 的响应不是对象")
    key = joined.get("connected_device")
    if not isinstance(key, str) or not key:
        _raise_failure(state, phase, "Host 加入 Edge 的响应缺少 connected_device")
    if joined.get("type") != "snapshot":
        _raise_failure(state, phase, "Host 加入 Edge 的响应不是 workspace snapshot")
    devices = joined.get("devices")
    if not isinstance(devices, list) or not any(isinstance(item, dict) and item.get("device_id") == key
                                               for item in devices):
        _raise_failure(state, phase, "Host 加入 Edge 后 devices 中没有新设备")
    revision = joined.get("revision")
    if isinstance(revision, bool) or not isinstance(revision, int):
        _raise_failure(state, phase, "Host 加入 Edge 的响应缺少 workspace revision")
    checks[phase] = {
        "connected_device": key,
        "selected": joined.get("selected"),
        "host_revision": revision,
        "device_count": len(devices),
    }
    return key, revision


def _select_device(state: RunState, client: Any, key: str, host_revision: int,
                   checks: dict[str, Any]) -> dict[str, Any]:
    phase = "select_device"
    body = {
        "workspace_id": "default",
        "action": "select",
        "device_id": key,
        "client_id": CLIENT_ID,
        "request_id": uuid.uuid4().hex,
        "base_revision": host_revision,
    }
    _, selected = _host_request(state, client, "POST", "/api/v1/workspace", phase=phase, body=body)
    if not isinstance(selected, dict) or selected.get("type") != "snapshot":
        _raise_failure(state, phase, "select 响应不是 workspace snapshot")
    if selected.get("selected") != key:
        _raise_failure(state, phase, f"select 后 selected={selected.get('selected')!r}，期望 {key!r}")
    devices = selected.get("devices")
    if not isinstance(devices, list) or not any(isinstance(item, dict) and item.get("device_id") == key
                                               for item in devices):
        _raise_failure(state, phase, "select 后 devices 中没有目标设备")
    checks[phase] = {
        "selected": selected.get("selected"),
        "host_revision": selected.get("revision"),
    }
    return selected


def _check_host_health(state: RunState, client: Any, summary: dict[str, Any],
                       checks: dict[str, Any]) -> None:
    phase = "health"
    _, health = _host_request(state, client, "GET", "/api/v1/health", phase=phase)
    if not isinstance(health, dict):
        _raise_failure(state, phase, "Host health 响应不是对象")
    if (health.get("service"), health.get("api_version"), health.get("mode")) != (
            "smartcar-debug", 1, "host"):
        _raise_failure(state, phase, "Host health 的 service/api_version/mode 不符合预期")
    if health.get("demo") is not False:
        _raise_failure(state, phase, "临时 Host 不应运行在 demo 模式")
    if health.get("remote_ca") is not True:
        _raise_failure(state, phase, "Host health 的 remote_ca 不是 true，CA 未成功加载")
    summary["host"].update({
        "version": health.get("version"),
        "instance_id": health.get("instance_id"),
        "remote_ca": health.get("remote_ca"),
        "tls": health.get("tls"),
    })
    checks[phase] = {
        "status": 200,
        "service": health.get("service"),
        "api_version": health.get("api_version"),
        "mode": health.get("mode"),
        "version": health.get("version"),
        "remote_ca": health.get("remote_ca"),
        "tls": health.get("tls"),
        "demo": health.get("demo"),
    }


def _device_ready(device: Any) -> bool:
    return (isinstance(device, dict)
            and device.get("online") is True
            and device.get("transport") == "remote"
            and isinstance(device.get("build_id"), str) and bool(device.get("build_id"))
            and isinstance(device.get("session_id"), str) and bool(device.get("session_id"))
            and isinstance(device.get("active_index"), str) and bool(device.get("active_index")))


def _find_device(devices: Any, key: str) -> dict[str, Any] | None:
    if not isinstance(devices, list):
        return None
    for item in devices:
        if isinstance(item, dict) and item.get("device_id") == key:
            return item
    return None


def _wait_for_device(state: RunState, client: Any, key: str, wait_seconds: float) -> dict[str, Any]:
    phase = "wait_device"
    deadline = time.monotonic() + wait_seconds
    while True:
        _, devices = _host_request(state, client, "GET", "/api/v1/devices", phase=phase)
        device = _find_device(devices, key)
        if _device_ready(device):
            return device
        if time.monotonic() >= deadline:
            _raise_failure(
                state,
                phase,
                f"等待远端设备就绪超时（{wait_seconds:g}s）：需要 Host 在线且 remote 设备具备 "
                "build_id/session_id/active_index",
            )
        time.sleep(0.2)


def _device_summary(device: dict[str, Any]) -> dict[str, Any]:
    return {
        "device_id": device.get("device_id"),
        "name": device.get("name"),
        "online": device.get("online"),
        "source": device.get("source"),
        "transport": device.get("transport"),
        "link_state": device.get("link_state"),
        "sample_state": device.get("sample_state"),
        "last_sample_age_ms": device.get("last_sample_age_ms"),
        "build_id": device.get("build_id"),
        "session_id": device.get("session_id"),
        "active_index": device.get("active_index"),
        "protocol": device.get("protocol"),
        "edge_revision": device.get("edge_revision"),
        "counters": device.get("counters"),
    }


def _workspace_snapshot(state: RunState, client: Any, key: str,
                        phase: str = "workspace") -> tuple[dict[str, Any], dict[str, Any]]:
    """Fetch the Host workspace and summarize only safe configuration fields."""

    _, workspace = _host_request(state, client, "GET", "/api/v1/workspace", phase=phase)
    if not isinstance(workspace, dict) or workspace.get("type") != "snapshot":
        _raise_failure(state, phase, "Host workspace 响应不是 snapshot")
    if workspace.get("selected") != key:
        _raise_failure(state, phase, f"Host workspace 的 selected={workspace.get('selected')!r}，期望 {key!r}")
    devices = workspace.get("devices")
    if not isinstance(devices, list) or _find_device(devices, key) is None:
        _raise_failure(state, phase, "Host workspace 的 devices 中缺少目标设备")
    watch = workspace.get("watch") if isinstance(workspace.get("watch"), dict) else {}
    plots = workspace.get("plots") if isinstance(workspace.get("plots"), dict) else {}
    recording = workspace.get("recording")
    summary = {
        "selected": workspace.get("selected"),
        "revision": workspace.get("revision"),
        "active_scheme": workspace.get("active_scheme"),
        "groups_revision": workspace.get("groups_revision"),
        "device_count": len(devices),
        "watch_var_counts": {str(dev): len(value) for dev, value in watch.items()
                             if isinstance(value, dict)},
        "plots_var_counts": {str(dev): len(value) for dev, value in plots.items()
                             if isinstance(value, dict)},
        "recording": recorder_summary(recording) if isinstance(recording, dict) else None,
    }
    return workspace, summary


def _check_workspace(state: RunState, client: Any, key: str, checks: dict[str, Any],
                     phase: str = "workspace") -> tuple[dict[str, Any], dict[str, Any]]:
    workspace, summary = _workspace_snapshot(state, client, key, phase)
    checks[phase] = summary
    return workspace, summary


def _inspect_demand(state: RunState, client: Any, key: str, device: dict[str, Any],
                    phase: str = "demand") -> tuple[dict[str, Any], list[str], dict[str, Any]]:
    """Read demand, including the legitimate empty-demand state (read-only mode)."""

    _, demand = _host_request(state, client, "GET", "/api/v1/demand", phase=phase,
                              params={"device_id": key})
    if not isinstance(demand, dict):
        _raise_failure(state, phase, "Host demand 响应不是对象")
    if demand.get("device_id") != key:
        _raise_failure(state, phase, f"demand.device_id={demand.get('device_id')!r}，期望 {key!r}")
    if demand.get("session_id") != device.get("session_id"):
        _raise_failure(state, phase, "demand.session_id 与 devices 中的当前会话不一致")
    if demand.get("build_id") != device.get("build_id"):
        _raise_failure(state, phase, "demand.build_id 与 devices 中的当前固件不一致")
    variables = demand.get("variables")
    if not isinstance(variables, dict):
        _raise_failure(state, phase, "Host demand 响应缺少 variables 对象")
    keys = list(variables.keys())
    variables_summary = []
    has_temporary = False
    for var_key in keys:
        item = variables.get(var_key)
        if not isinstance(item, dict):
            _raise_failure(state, phase, f"demand.variables[{var_key!r}] 不是对象")
        consumer_entries = item.get("consumers")
        consumers = [entry.get("consumer") for entry in consumer_entries
                     if isinstance(entry, dict) and isinstance(entry.get("consumer"), str)] \
            if isinstance(consumer_entries, list) else []
        if "temporary" in consumers:
            has_temporary = True
        variables_summary.append({
            "var_key": var_key,
            "name": item.get("name"),
            "type_name": item.get("type_name"),
            "requested_period_ms": item.get("requested_period_ms"),
            "effective_period_ms": item.get("effective_period_ms"),
            "consumers": consumers,
        })
    log_sites = demand.get("log_sites")
    summary = {
        "device_id": demand.get("device_id"),
        "build_id": demand.get("build_id"),
        "session_id": demand.get("session_id"),
        "count": len(variables),
        "var_keys": keys,
        "variables": variables_summary,
        "log_site_count": len(log_sites) if isinstance(log_sites, dict) else 0,
        "source": "temporary_watch" if has_temporary else ("persistent" if keys else "none"),
        "skipped_no_demand": not keys,
    }
    if not keys:
        summary["note"] = (
            "当前没有采样需求；只读模式跳过 /latest 等待并继续检查历史/错误契约；"
            "短录制模式将由临时 watch 触发 demand"
        )
    return demand, keys, summary


def _wait_for_demand_keys(state: RunState, client: Any, key: str, device: dict[str, Any],
                          required_keys: list[str], wait_seconds: float,
                          keepalive: Any = None) -> tuple[dict[str, Any], dict[str, Any]]:
    phase = "temporary_watch_demand"
    deadline = time.monotonic() + wait_seconds
    while True:
        if keepalive is not None:
            keepalive()
        demand, keys, summary = _inspect_demand(state, client, key, device, phase=phase)
        variables = demand.get("variables") or {}
        ready = all(
            var_key in variables
            and any(isinstance(entry, dict) and entry.get("consumer") == "temporary"
                    for entry in (variables[var_key].get("consumers") or []))
            for var_key in required_keys
        )
        if ready:
            return demand, summary
        if time.monotonic() >= deadline:
            _raise_failure(
                state,
                phase,
                f"等待临时 watch 两个变量出现在 /demand 超时（{wait_seconds:g}s）；"
                f"仍然缺少临时需求：{[k for k in required_keys if k not in keys or k not in variables]}",
            )
        time.sleep(0.2)


def _wait_for_latest(state: RunState, client: Any, key: str, session_id: str,
                     wait_seconds: float, *, required_keys: list[str] | None = None,
                     keepalive: Any = None) -> dict[str, Any]:
    phase = "latest"
    required = list(required_keys or [])
    deadline = time.monotonic() + wait_seconds
    while True:
        if keepalive is not None:
            keepalive()
        _, latest = _host_request(state, client, "GET", "/api/v1/latest", phase=phase)
        entry = latest.get(key) if isinstance(latest, dict) else None
        values = entry.get("values") if isinstance(entry, dict) else None
        if (isinstance(entry, dict) and entry.get("session_id") == session_id
                and isinstance(values, dict) and values
                and all(var_key in values for var_key in required)):
            return entry
        if time.monotonic() >= deadline:
            missing = [var_key for var_key in required if not isinstance(values, dict) or var_key not in values]
            suffix = f"；缺少变量 {missing}" if missing else ""
            _raise_failure(
                state,
                phase,
                f"等待 Host /latest 出现所选设备样本超时（{wait_seconds:g}s）{suffix}；"
                "请检查 Edge 到 Host 的 UDP 路径、采样需求和设备在线状态",
            )
        time.sleep(0.2)


def _verify_latest_devices(state: RunState, client: Any, key: str, session_id: str,
                           build_id: str, checks: dict[str, Any], *,
                           required_keys: list[str] | None = None) -> tuple[dict[str, Any], dict[str, Any]]:
    required = list(required_keys or [])
    _, latest = _host_request(state, client, "GET", "/api/v1/latest", phase="latest")
    latest_entry = latest.get(key) if isinstance(latest, dict) else None
    latest_values = latest_entry.get("values") if isinstance(latest_entry, dict) else None
    if not isinstance(latest_entry, dict) or not isinstance(latest_values, dict) or not latest_values:
        _raise_failure(state, "latest", "复核时 /latest 不再包含所选设备的非空 values")
    if latest_entry.get("session_id") != session_id:
        _raise_failure(state, "latest", "复核时 /latest 的 session_id 已变化，请重试")
    missing = [var_key for var_key in required if var_key not in latest_values]
    if missing:
        _raise_failure(state, "latest", f"复核时 /latest 缺少需要的变量：{missing}")
    _, devices = _host_request(state, client, "GET", "/api/v1/devices", phase="devices")
    device = _find_device(devices, key)
    if not _device_ready(device):
        _raise_failure(state, "devices", "复核时所选远端设备不在线或索引未就绪")
    if device.get("session_id") != session_id or device.get("build_id") != build_id:
        _raise_failure(state, "devices", "复核时 devices 的 session_id/build_id 与 demand/latest 不一致")
    latest_keys = list(latest_values.keys())
    checks["latest"] = {
        "device_id": key,
        "session_id": latest_entry.get("session_id"),
        "value_count": len(latest_values),
        "var_keys": latest_keys[:16],
        "required_var_keys": required,
        "required_keys_present": all(var_key in latest_values for var_key in required),
        "values": {var_key: latest_values[var_key] for var_key in latest_keys[:8]},
        "values_truncated": len(latest_keys) > 8,
    }
    checks["devices"] = {
        "count": len(devices) if isinstance(devices, list) else 0,
        "selected": _device_summary(device),
    }
    return device, checks["devices"]["selected"]


def _check_devices_only(state: RunState, client: Any, key: str, session_id: str,
                        build_id: str, checks: dict[str, Any]) -> dict[str, Any]:
    """Final devices check for the no-demand read-only branch (no /latest wait)."""

    _, devices = _host_request(state, client, "GET", "/api/v1/devices", phase="devices")
    device = _find_device(devices, key)
    if not _device_ready(device):
        _raise_failure(state, "devices", "所选远端设备不在线或索引未就绪")
    if device.get("session_id") != session_id or device.get("build_id") != build_id:
        _raise_failure(state, "devices", "devices 的 session_id/build_id 与 demand 不一致")
    checks["devices"] = {
        "count": len(devices) if isinstance(devices, list) else 0,
        "selected": _device_summary(device),
    }
    return device


def _session_detail_summary(detail: Any) -> dict[str, Any]:
    return {
        "session_id": detail.get("session_id"),
        "device_id": detail.get("device_id"),
        "build_id": detail.get("build_id"),
        "status": detail.get("status"),
        "incomplete": detail.get("incomplete"),
        "active": detail.get("active"),
        "complete": detail.get("complete"),
        "reason": detail.get("reason"),
        "origin": detail.get("origin"),
        "samples": detail.get("samples"),
        "dropped": detail.get("dropped"),
        "gaps": detail.get("gaps"),
        "segment_count": detail.get("segment_count"),
        "duration_ms": detail.get("duration_ms"),
        "variable_count": len(session_variable_keys(detail)),
        "var_keys": session_variable_keys(detail),
    }


def _get_session_detail(state: RunState, client: Any, sid: str) -> dict[str, Any]:
    _, detail = _host_request(state, client, "GET", f"/api/v1/history/sessions/{sid}",
                              phase="history_session")
    if not isinstance(detail, dict):
        _raise_failure(state, "history_session", "录制会话详情响应不是对象")
    if detail.get("session_id") != sid:
        _raise_failure(state, "history_session", "录制会话详情的 session_id 与请求不一致")
    return detail


def _get_sessions_list(state: RunState, client: Any, *, params: dict[str, Any] | None = None) -> dict[str, Any]:
    _, payload = _host_request(state, client, "GET", "/api/v1/history/sessions", phase="history_sessions",
                               params=params or {"page": 1, "page_size": 50, "order": "desc"})
    if not isinstance(payload, dict) or not isinstance(payload.get("sessions"), list):
        _raise_failure(state, "history_sessions", "history sessions 响应缺少 sessions 数组")
    return payload


def _check_history_samples(state: RunState, client: Any, sid: str, var_keys: list[str],
                           checks: dict[str, Any]) -> dict[str, Any]:
    if len(var_keys) != 2:
        _raise_failure(state, "history_samples", "多变量 history 需要恰好两个 var_key")
    params = {
        "session_id": sid,
        "var_keys": ",".join(var_keys),
        "page": 1,
        "page_size": 100,
        "order": "asc",
    }
    _, payload = _host_request(state, client, "GET", "/api/v1/history/samples",
                               phase="history_samples", params=params)
    try:
        summary = validate_history_series(payload, var_keys)
    except ValueError as exc:
        _raise_failure(state, "history_samples", f"Host→Edge 多变量 history 校验失败：{exc}")
    if summary.get("session_id") != sid:
        _raise_failure(
            state,
            "history_samples",
            f"history samples 返回的 session_id={summary.get('session_id')!r}，期望 {sid!r}",
        )
    checks["history_samples"] = summary
    return summary


def _check_history_segments(state: RunState, client: Any, sid: str,
                            checks: dict[str, Any]) -> dict[str, Any]:
    params = {"session_id": sid, "page": 1, "page_size": 100}
    _, payload = _host_request(state, client, "GET", "/api/v1/history/segments",
                               phase="history_segments", params=params)
    if not isinstance(payload, dict) or not isinstance(payload.get("segments"), list):
        _raise_failure(state, "history_segments", "history segments 响应缺少 segments 数组")
    segments = payload["segments"]
    total = payload.get("total")
    if not segments or isinstance(total, bool) or not isinstance(total, int) or total < 1:
        _raise_failure(state, "history_segments", "目标会话没有历史分段（segments 为空）")
    for segment in segments:
        if not isinstance(segment, dict) or segment.get("session_id") != sid:
            _raise_failure(state, "history_segments", "segments 中存在非目标会话的分段")
    complete = [item for item in segments
                if item.get("complete") is True and item.get("incomplete") is not True
                and item.get("corrupt") is not True]
    if not complete:
        _raise_failure(state, "history_segments", "目标会话没有完整且未损坏的历史分段")
    segment_summary = []
    for item in segments:
        segment_summary.append({
            key: item.get(key) for key in (
                "ordinal", "name", "status", "complete", "incomplete", "corrupt",
                "indexed", "size_bytes", "samples", "duration_us",
            ) if key in item
        })
    summary = {
        "session_id": sid,
        "total": total,
        "count": len(segments),
        "complete_count": len(complete),
        "samples": sum(item.get("samples", 0) for item in segments
                       if isinstance(item.get("samples"), int)),
        "segments": segment_summary,
    }
    checks["history_segments"] = summary
    return summary


def _check_history_readonly(state: RunState, client: Any,
                            checks: dict[str, Any]) -> tuple[str | None, list[str], str | None]:
    """Read-only history check; an empty Edge history is a recorded skip, not failure."""

    phase = "history_pick_session"
    payload = _get_sessions_list(state, client)
    if not payload["sessions"]:
        checks["history_sessions"] = {
            "total": payload.get("total", 0),
            "returned": 0,
            "selected_session_id": None,
            "skipped_no_history": True,
            "note": "Edge 历史中没有录制会话；跳过双变量 samples/segments，404/422 错误契约仍继续检查",
        }
        for key in ("history_session", "history_samples", "history_segments"):
            checks[key] = {"skipped_no_history": True}
        return None, [], "no_sessions"
    try:
        chosen = choose_history_session(payload["sessions"])
    except ValueError as exc:
        checks["history_sessions"] = {
            "total": payload.get("total"),
            "returned": len(payload["sessions"]),
            "selected_session_id": None,
            "skipped_no_history": True,
            "skipped_multi_variable_history": True,
            "note": "现有历史会话中没有 completed、非 active、samples>0 且至少两个变量的会话；"
                    "跳过双变量 samples/segments，404/422 错误契约仍继续检查",
        }
        for key in ("history_session", "history_samples", "history_segments"):
            checks[key] = {"skipped_multi_variable_history": True}
        return None, [], "no_multi_variable_history"
    sid = chosen.get("session_id")
    if not isinstance(sid, str) or not sid:
        _raise_failure(state, phase, "选中的历史会话缺少 session_id")
    checks["history_sessions"] = {
        "total": payload.get("total"),
        "returned": len(payload["sessions"]),
        "selected_session_id": sid,
        "order": "desc",
    }
    detail = _get_session_detail(state, client, sid)
    keys = session_variable_keys(detail)
    if len(keys) < 2:
        _raise_failure(state, "history_session", "选中的历史会话详情中少于两个变量")
    if detail.get("status") != "completed" or detail.get("incomplete") is True or detail.get("active") is True:
        _raise_failure(state, "history_session", "选中的历史会话不是 completed 状态")
    checks["history_session"] = _session_detail_summary(detail)
    return sid, keys[:2], None


def _record_action(state: RunState, client: Any, key: str, action: str, phase: str, *,
                   retry_conflict: bool = True,
                   before_submit: Any = None,
                   context: dict[str, Any] | None = None) -> dict[str, Any]:
    """Fetch fresh revisions, then submit record_start/record_stop to the Host.

    ``before_submit(workspace, device)`` runs on the freshly fetched snapshot
    that will be used to build the command, before the POST; it may raise
    ``_StopRefused`` to veto an unsafe record_stop without sending anything.
    ``device`` may be ``None`` for the guard to report ``device_missing``.
    ``context`` receives the command identity (client/request id, Host device,
    device/MCU session) and whether a POST was actually dispatched
    (``submitted``).
    """

    if context is not None:
        context["submitted"] = False
    attempts = 2 if retry_conflict else 1
    for attempt in range(attempts):
        _, workspace = _host_request(state, client, "GET", "/api/v1/workspace", phase=phase)
        device: Any = None
        if before_submit is not None:
            # Let the ownership guard judge the raw workspace/device snapshot
            # (including unreadable/missing states) before the generic checks,
            # so a refused stop is reported with its precise verdict code.
            _, devices = _host_request(state, client, "GET", "/api/v1/devices", phase=phase)
            device = _find_device(devices, key)
            before_submit(workspace, device)
        if not isinstance(workspace, dict) or workspace.get("type") != "snapshot":
            _raise_failure(state, phase, "读取 Host workspace 失败")
        if workspace.get("selected") != key:
            _raise_failure(state, phase, "Host 当前选中设备不是目标远端设备")
        if device is None:
            _, devices = _host_request(state, client, "GET", "/api/v1/devices", phase=phase)
            device = _find_device(devices, key)
        if not _device_ready(device):
            _raise_failure(state, phase, "提交录制命令前远端设备已离线或索引未就绪")
        try:
            command = remote_record_command(workspace.get("revision"), device, action,
                                            uuid.uuid4().hex, CLIENT_ID)
        except ValueError as exc:
            _raise_failure(state, phase, f"生成录制命令失败：{exc}")
        if context is not None:
            context.update({
                "client_id": command["client_id"],
                "request_id": command["request_id"],
                "host_device_id": key,
                "device_session": device["session_id"],
            })
        if context is not None:
            context["submitted"] = True
        try:
            _, answer = _host_request(state, client, "POST", "/api/v1/workspace", phase=phase, body=command)
        except HarnessFailure as exc:
            if (retry_conflict and attempt + 1 < attempts and isinstance(exc.response, dict)
                    and exc.response.get("status") == 409):
                time.sleep(0.3)
                continue
            raise
        if not isinstance(answer, dict):
            _raise_failure(state, phase, f"{action} 响应不是对象")
        if answer.get("device_id") not in (None, key):
            _raise_failure(state, phase, f"{action} 响应 device_id={answer.get('device_id')!r}，期望 {key!r}")
        return answer
    raise AssertionError("unreachable")  # pragma: no cover


def _report_ambiguous_start(state: RunState, client: Any, key: str, baseline_session: Any,
                            summary: dict[str, Any], *, reason: str,
                            code: str = "unowned_ambiguous_start") -> None:
    """Refuse automatic stop after an unconfirmed start; report read-only evidence.

    Host/Edge expose no owner on recorder state, so after a lost/malformed
    record_start response the harness cannot prove that a new active recording
    belongs to this run.  It must never send record_stop in that case: a
    best-effort stop could terminate another client's recording.  Only a
    read-only workspace observation is added to ``summary["cleanup"]``.
    """

    cleanup = summary["cleanup"]
    cleanup["ambiguous_record_start"] = True
    cleanup["record_stop_attempted"] = False
    cleanup["record_stopped"] = False
    cleanup["record_cleanup"] = {
        "decision": "refused",
        "allowed": False,
        "code": code,
        "message": (
            "record_start 结果不确定或缺少本次启动的归属，无法确认当前 active 录制是否由本脚本创建；"
            "已拒绝自动 record_stop（不发送任何停止请求）。请先人工核对 Edge 当前录制；"
            "若确认是本脚本遗留的短录制，请在 Edge 页面或客户端手动停止。"
        ),
        "reason": reason,
        "note": "仅做只读观测，不改变录制/设备状态；不属于本次启动的录制不会被停止",
    }
    try:
        _, workspace = _host_request(state, client, "GET", "/api/v1/workspace",
                                     phase="record_cleanup")
    except HarnessFailure as exc:
        cleanup["record_cleanup"]["observation"] = {"readable": False, "error": exc.as_dict()}
        return
    recording = workspace.get("recording") if isinstance(workspace, dict) else None
    observation: dict[str, Any] = {
        "readable": True,
        "baseline_recording_session_id": baseline_session,
        "recording": recorder_summary(recording) if isinstance(recording, dict) else None,
    }
    if isinstance(recording, dict):
        if recording.get("active") is not True:
            observation["new_active_recording_observed"] = False
            observation["note"] = "观测时录制已非 active；未发送 record_stop"
        else:
            observed_sid = recording.get("session_id")
            new_active = (isinstance(observed_sid, str) and bool(observed_sid)
                          and observed_sid != baseline_session)
            observation["new_active_recording_observed"] = new_active
            if new_active:
                observation["note"] = (
                    "观测到基线之后的新 active 录制，但其归属无法与本次 record_start 绑定；"
                    "未发送 record_stop，需人工确认"
                )
            else:
                observation["note"] = (
                    "观测到 active 录制，但无法确认它是基线之后新启动的录制；未发送 record_stop"
                )
    cleanup["record_cleanup"]["observation"] = observation


def _stop_owned_recording(state: RunState, client: Any, key: str, claim: Any,
                          target: dict[str, Any], *, phase: str) -> dict[str, Any]:
    """Send record_stop only after re-confirming this run's claim on fresh state.

    ``target`` receives the evidence fields shared with the top-level cleanup
    block (``record_stop_attempted`` / ``record_stopped`` / ``record_stop`` /
    ``record_stop_error`` / ``record_cleanup``).  Raises HarnessFailure when the
    stop is refused or cannot be confirmed; ``target`` still carries evidence.

    The decision is evaluated on the same workspace/device snapshot that builds
    the stop command.  There is no atomic compare-and-stop in the protocol, so
    the response's recording session id is also checked after the POST.
    """

    target["record_stop_attempted"] = False
    target["record_stopped"] = False
    target.pop("record_stop_error", None)
    context: dict[str, Any] = {}

    def guard(workspace: Any, device: Any) -> None:
        verdict = recording_stop_verdict(claim, workspace, [device], key)
        target["record_cleanup"] = verdict
        if verdict.get("allowed") is not True:
            raise _StopRefused(verdict)

    try:
        answer = _record_action(state, client, key, "record_stop", phase,
                                retry_conflict=True, before_submit=guard, context=context)
    except _StopRefused as exc:
        target["record_stop_attempted"] = bool(context.get("submitted"))
        verdict = exc.verdict
        raise HarnessFailure(
            phase,
            f"录制归属守卫拒绝自动 record_stop（{verdict.get('code')}）：{verdict.get('message')}",
            request=state.last_request,
            response=state.last_response,
        ) from exc
    except HarnessFailure as exc:
        target["record_stop_attempted"] = bool(context.get("submitted"))
        target["record_stop_error"] = exc.as_dict()
        previous = target.get("record_cleanup") if isinstance(target.get("record_cleanup"), dict) else {}
        target["record_cleanup"] = {
            **previous,
            "decision": "error",
            "allowed": False,
            "code": "stop_request_failed",
            "message": f"归属校验未拒绝，但 record_stop 请求失败：{exc.message}",
        }
        raise

    target["record_stop_attempted"] = True
    target["record_stop"] = recorder_summary(answer)
    base_cleanup = dict(target.get("record_cleanup") or {})
    if answer.get("active") is not False:
        message = (f"record_stop 未明确确认 active=false（返回 active={answer.get('active')!r}）"
                   "（stop_not_confirmed）")
        target["record_stop_error"] = message
        target["record_cleanup"] = {**base_cleanup, "decision": "failed", "allowed": False,
                                    "code": "stop_not_confirmed", "message": message}
        raise HarnessFailure(phase, message, request=state.last_request,
                             response=state.last_response)
    returned_sid = answer.get("session_id")
    expected_sid = claim.get("recording_session_id") if isinstance(claim, dict) else None
    if returned_sid != expected_sid:
        message = (f"录制停止后归属校验失败（stop_session_mismatch）：record_stop 返回 "
                   f"session_id={returned_sid!r}，与本次启动的录制 {expected_sid!r} 不一致；"
                   "无法确认停止的是同一录制")
        target["record_stop_error"] = message
        target["record_cleanup"] = {**base_cleanup, "decision": "failed", "allowed": False,
                                    "code": "stop_session_mismatch", "message": message}
        raise HarnessFailure(phase, message, request=state.last_request,
                             response=state.last_response)
    target["record_stopped"] = True
    target["record_cleanup"] = {**base_cleanup, "decision": "stopped", "allowed": True,
                                "message": "record_stop 已停止并确认是本次启动的同一录制"}
    return answer


def _run_short_record(state: RunState, client: Any, key: str, device: dict[str, Any],
                      record_var_keys: list[str], record_seconds: float,
                      wait_seconds: float, summary: dict[str, Any], *,
                      keepalive: Any = None) -> None:
    """Run record_start -> wait -> record_stop with ownership-guarded cleanup.

    record_stop is only ever sent after a fresh snapshot confirms the recording
    started by this request is still the same active publishing session and the
    target device/MCU session is unchanged.  An unconfirmed start (lost or
    malformed response) is never auto-stopped; the refusal is reported in
    ``summary["cleanup"]["record_cleanup"]``.
    """

    checks = summary["checks"]
    record = {
        "requested_seconds": record_seconds,
        "active_seconds": None,
        "start": None,
        "stop": None,
        "session": None,
    }
    summary["record"] = record
    cleanup = summary["cleanup"]

    # Refuse to join an already-running recording; never stop another client's session.
    state.phase = "record_preflight"
    _, workspace = _host_request(state, client, "GET", "/api/v1/workspace", phase="record_preflight")
    if not isinstance(workspace, dict) or workspace.get("type") != "snapshot":
        _raise_failure(state, "record_preflight", "读取 Host workspace 失败，无法确认当前录制状态")
    baseline_rec = workspace.get("recording")
    if not isinstance(baseline_rec, dict):
        _raise_failure(state, "record_preflight", "Host workspace 缺少远端录制状态（recording）")
    if baseline_rec.get("active") is True:
        _raise_failure(
            state,
            "record_preflight",
            "Edge 已有录制会话正在运行；脚本拒绝并发短录制，也不会停止其他客户端的录制",
        )
    baseline_session = baseline_rec.get("session_id")
    claim: dict[str, Any] | None = None
    session_id: str | None = None
    started = False

    try:
        state.phase = "record_start"
        start_context: dict[str, Any] = {}
        try:
            start_state = _record_action(state, client, key, "record_start", "record_start",
                                         retry_conflict=True, context=start_context)
        except HarnessFailure as exc:
            # A timeout, transport error, 5xx or malformed 2xx can be ambiguous:
            # Edge may have started a recording before Host lost the reply.
            # There is no owner id on recorder state, so never guess and stop:
            # report the unowned/ambiguous start read-only and let the operator
            # decide.  A definitive 4xx rejection did not start anything.
            status = exc.response.get("status") if isinstance(exc.response, dict) else None
            if start_failure_is_ambiguous(status):
                _report_ambiguous_start(
                    state, client, key, baseline_session, summary,
                    reason=f"record_start 失败且无法确认是否已启动：{exc.message}",
                )
            else:
                cleanup["record_stop_attempted"] = False
                cleanup["record_stopped"] = False
                cleanup["record_cleanup"] = {
                    "decision": "not_started",
                    "allowed": False,
                    "code": "start_rejected",
                    "message": (
                        f"record_start 被明确拒绝（HTTP {status}），未确认启动，不发送 record_stop；"
                        "不会停止其他客户端的录制"
                    ),
                }
            raise
        if not isinstance(start_state, dict):
            record["start"] = {"raw": bounded_value(start_state)}
            _report_ambiguous_start(
                state, client, key, baseline_session, summary,
                reason="record_start 返回的响应不是对象，无法确认启动结果与归属",
                code="start_response_without_ownership",
            )
            _raise_failure(
                state, "record_start",
                "record_start 响应不是对象；无法绑定本次启动归属，已拒绝自动 record_stop",
            )
        record["start"] = recorder_summary(start_state)
        if start_state.get("active") is not True:
            cleanup["record_stop_attempted"] = False
            cleanup["record_stopped"] = False
            cleanup["record_cleanup"] = {
                "decision": "not_started",
                "allowed": False,
                "code": "start_not_active",
                "message": (
                    "record_start 未返回 active=true，未确认本次启动；不发送 record_stop，"
                    "也不会停止其他录制"
                ),
            }
            _raise_failure(
                state,
                "record_start",
                "record_start 未进入 active 状态；未产生可等待的短录制，也未自动停止任何录制",
            )
        claim = record_start_claim(
            start_state,
            device_key=key,
            device_session=start_context.get("device_session"),
            client_id=start_context.get("client_id"),
            request_id=start_context.get("request_id"),
            baseline_session=baseline_session,
        )
        if claim is None:
            _report_ambiguous_start(
                state, client, key, baseline_session, summary,
                reason=(
                    "record_start 响应缺少有效 session_id，或无法绑定本次请求/client、"
                    "设备 session 与新的录制 session"
                ),
                code="start_response_without_ownership",
            )
            _raise_failure(
                state, "record_start",
                "record_start 响应缺少有效 session_id 或无法绑定本次启动归属；已拒绝自动 record_stop",
            )
        session_id = claim["recording_session_id"]
        started = True
        record["session_id"] = session_id
        record["ownership"] = {
            field: claim[field] for field in (
                "client_id", "request_id", "host_device_id", "device_session_id",
                "recording_session_id", "baseline_session_id",
            )
        }

        sleep_began = time.monotonic()
        sleep_until = sleep_began + record_seconds
        while True:
            if keepalive is not None:
                keepalive()
            remaining = sleep_until - time.monotonic()
            if remaining <= 0:
                break
            time.sleep(min(0.25, remaining))
        record["active_seconds"] = round(time.monotonic() - sleep_began, 3)

        state.phase = "record_stop"
        stop_target: dict[str, Any] = {}
        try:
            _stop_owned_recording(state, client, key, claim, stop_target, phase="record_stop")
        except HarnessFailure:
            record["stop"] = stop_target.get("record_stop")
            record["stop_cleanup"] = stop_target
            raise
        record["stop"] = stop_target.get("record_stop")
        record["stop_cleanup"] = stop_target
        started = False

        # The writer thread closes the MCAP and finishes the history index after
        # the stop request returns; wait for a completed, non-empty session.
        state.phase = "history_session"
        deadline = time.monotonic() + wait_seconds
        while True:
            _, detail = _host_request(state, client, "GET", f"/api/v1/history/sessions/{session_id}",
                                      phase="history_session", allowed=(200, 404))
            if isinstance(detail, dict) and detail.get("session_id") == session_id and detail.get("active") is not True:
                if detail.get("status") != "completed" or detail.get("incomplete") is True:
                    checks["history_session"] = _session_detail_summary(detail)
                    _raise_failure(
                        state,
                        "history_session",
                        f"短录制会话未正常完成：status={detail.get('status')!r}，"
                        f"incomplete={detail.get('incomplete')!r}，reason={detail.get('reason')!r}",
                    )
                samples = detail.get("samples")
                if isinstance(samples, int) and not isinstance(samples, bool) and samples > 0:
                    break
                checks["history_session"] = _session_detail_summary(detail)
                _raise_failure(state, "history_session", "短录制会话已完成，但 samples=0（没有落盘样本）")
            if time.monotonic() >= deadline:
                _raise_failure(
                    state,
                    "history_session",
                    f"等待短录制会话完成历史索引超时（{wait_seconds:g}s）",
                )
            time.sleep(0.2)
        checks["history_session"] = _session_detail_summary(detail)
        record["session"] = checks["history_session"]

        listed = _get_sessions_list(state, client, params={
            "session_id": session_id, "page": 1, "page_size": 10, "order": "desc",
        })
        matching = [item for item in listed["sessions"]
                    if isinstance(item, dict) and item.get("session_id") == session_id]
        if not matching:
            _raise_failure(state, "history_sessions", "新录制会话未出现在 history/sessions 列表中")
        if matching[0].get("samples") != detail.get("samples"):
            _raise_failure(state, "history_sessions", "history/sessions 与详情中的 samples 不一致")
        checks["history_sessions"] = {
            "total": listed.get("total"),
            "returned": len(listed["sessions"]),
            "selected_session_id": session_id,
            "samples": matching[0].get("samples"),
            "status": matching[0].get("status"),
        }
        session_keys = session_variable_keys(detail)
        missing = [var_key for var_key in record_var_keys if var_key not in session_keys]
        if missing:
            _raise_failure(
                state,
                "history_session",
                f"短录制会话未包含启动前选定的两个 demand 变量：缺少 {missing}",
            )
        _check_history_samples(state, client, session_id, record_var_keys, checks)
        _check_history_segments(state, client, session_id, checks)
    finally:
        if started and claim is not None:
            try:
                _stop_owned_recording(state, client, key, claim, cleanup,
                                      phase="record_stop_cleanup")
            except HarnessFailure:
                # Evidence was already recorded in summary["cleanup"]; keep the
                # primary failure/exception from the try block.
                pass


def _temporary_watch_change(state: RunState, client: Any, key: str, action: str, *,
                            watch_key: str | None = None, period: int | None = None,
                            phase: str = "temporary_watch") -> dict[str, Any]:
    """Send only watch_temporary/watch_renew for this script's own actor."""

    if action not in {"watch_temporary", "watch_renew"}:
        raise ValueError("只允许临时监看动作")
    for attempt in range(2):
        _, workspace = _host_request(state, client, "GET", "/api/v1/workspace", phase=phase)
        if not isinstance(workspace, dict) or workspace.get("type") != "snapshot":
            _raise_failure(state, phase, "读取 Host workspace 失败，无法提交临时监看动作")
        _, devices = _host_request(state, client, "GET", "/api/v1/devices", phase=phase)
        device = _find_device(devices, key)
        if not _device_ready(device):
            _raise_failure(state, phase, "临时监看操作前远端设备未就绪或会话已切换")
        command: dict[str, Any] = {
            "workspace_id": "default",
            "action": action,
            "device_id": key,
            "session_id": device["session_id"],
            "client_id": CLIENT_ID,
            "request_id": uuid.uuid4().hex,
            "base_revision": workspace.get("revision"),
        }
        if action == "watch_temporary":
            command["key"] = watch_key
            command["period"] = period
        try:
            _, answer = _host_request(state, client, "POST", "/api/v1/workspace",
                                      phase=phase, body=command)
        except HarnessFailure as exc:
            if (attempt == 0 and isinstance(exc.response, dict)
                    and exc.response.get("status") == 409):
                time.sleep(0.3)
                continue
            raise
        if not isinstance(answer, dict) or answer.get("type") != "temporary_watch":
            _raise_failure(state, phase, f"{action} 响应不是 temporary_watch")
        if answer.get("device_id") != key:
            _raise_failure(state, phase, f"{action} 响应 device_id={answer.get('device_id')!r}，期望 {key!r}")
        if not isinstance(answer.get("entries"), dict):
            _raise_failure(state, phase, f"{action} 响应缺少 entries 对象")
        return answer
    raise AssertionError("unreachable")  # pragma: no cover


def _get_temp_watch_variables(state: RunState, client: Any, key: str, device: dict[str, Any],
                              checks: dict[str, Any]) -> list[dict[str, Any]]:
    phase = "temporary_watch_index"
    digest = device.get("active_index")
    if not isinstance(digest, str) or not digest:
        _raise_failure(state, phase, "设备缺少 active_index，无法选择临时监看变量")
    _, index = _host_request(state, client, "GET", f"/api/v1/indexes/{quote(digest, safe='')}",
                             phase=phase)
    if not isinstance(index, dict) or not isinstance(index.get("variables"), list):
        _raise_failure(state, phase, "活动索引响应缺少 variables 数组")
    if index.get("build_id") not in (None, "", device.get("build_id")):
        _raise_failure(state, phase, "活动索引的 build_id 与设备当前固件不一致")
    try:
        chosen = choose_temporary_watch_variables(index)
    except ValueError as exc:
        _raise_failure(state, phase, str(exc))
    checks["temporary_watch_index"] = {
        "digest": digest,
        "variable_count": len(index["variables"]),
        "chosen": chosen,
    }
    return chosen


def _run_record_with_temporary_watch(state: RunState, client: Any, key: str,
                                     device: dict[str, Any], record_seconds: float,
                                     wait_seconds: float, summary: dict[str, Any],
                                     baseline_workspace_digest: str) -> None:
    """Trigger demand with two readable index vars via watch_temporary, then release.

    This path never creates/loads/deletes a scheme and never edits watch/plots.
    Only this script's own temporary actor entries are added, renewed and removed.
    """

    checks = summary["checks"]
    variables = _get_temp_watch_variables(state, client, key, device, checks)
    watch_keys = [item["var_key"] for item in variables]
    temporary: dict[str, Any] = {
        "used": True,
        "temporary_subscription": True,
        "note": "短录制通过 watch_temporary 临时订阅两个当前索引可读变量；不修改方案/watch/plots，结束后逐个释放",
        "actions": ["watch_temporary", "watch_renew"],
        "period_ms": TEMP_WATCH_PERIOD_MS,
        "variables": variables,
        "added_keys": [],
        "released_keys": [],
        "entries_before_release": None,
        "entries_after_release": None,
        "temporary_demand_remaining": None,
        "workspace_config_unchanged": None,
        "cleanup_ok": False,
    }
    summary["temporary_watch"] = temporary
    added: list[str] = []
    last_renew = {"at": time.monotonic()}

    def keepalive() -> None:
        if not added or time.monotonic() - last_renew["at"] < TEMP_WATCH_RENEW_INTERVAL:
            return
        answer = _temporary_watch_change(state, client, key, "watch_renew",
                                         phase="temporary_watch_renew")
        entries = answer["entries"]
        missing = [var_key for var_key in added if var_key not in entries]
        if missing:
            _raise_failure(state, "temporary_watch_renew",
                           f"临时监看续租后缺少变量：{missing}")
        temporary["entries_before_release"] = entries
        last_renew["at"] = time.monotonic()

    succeeded = False
    try:
        for variable in variables:
            var_key = variable["var_key"]
            answer = _temporary_watch_change(
                state, client, key, "watch_temporary", watch_key=var_key,
                period=TEMP_WATCH_PERIOD_MS, phase="temporary_watch_start",
            )
            added.append(var_key)
            entries = answer["entries"]
            if not all(item in entries for item in added):
                _raise_failure(
                    state,
                    "temporary_watch_start",
                    f"临时监看添加后 entries 未包含已添加变量：{added}（当前 {list(entries)}）",
                )
            temporary["added_keys"] = list(added)
            temporary["entries_before_release"] = entries
            last_renew["at"] = time.monotonic()

        demand, demand_summary = _wait_for_demand_keys(
            state, client, key, device, watch_keys, wait_seconds, keepalive,
        )
        checks["demand"] = demand_summary
        temporary["demand_consumers"] = {
            item["var_key"]: item.get("consumers", [])
            for item in demand_summary["variables"] if item["var_key"] in watch_keys
        }
        latest_entry = _wait_for_latest(state, client, key, device["session_id"],
                                        wait_seconds, required_keys=watch_keys,
                                        keepalive=keepalive)
        device_final, _ = _verify_latest_devices(
            state, client, key, latest_entry["session_id"], device["build_id"],
            checks, required_keys=watch_keys,
        )
        _run_short_record(state, client, key, device_final, watch_keys,
                          record_seconds, wait_seconds, summary, keepalive=keepalive)
        summary["record"]["temporary_watch"] = True
        succeeded = True
    finally:
        cleanup_errors: list[HarnessFailure] = []
        temporary["release_attempted"] = True
        for var_key in reversed(added):
            try:
                answer = _temporary_watch_change(
                    state, client, key, "watch_temporary", watch_key=var_key,
                    period=None, phase="temporary_watch_release",
                )
                entries = answer["entries"]
                temporary["entries_after_release"] = entries
                if var_key in entries:
                    cleanup_errors.append(HarnessFailure(
                        "temporary_watch_release",
                        f"调用 watch_temporary(period=None) 后 entries 仍包含 {var_key}",
                        request=state.last_request, response=state.last_response,
                    ))
                else:
                    temporary["released_keys"].append(var_key)
            except HarnessFailure as exc:
                cleanup_errors.append(exc)

        after_demand_request = None
        after_demand_response = None
        try:
            _, devices_after = _host_request(state, client, "GET", "/api/v1/devices",
                                             phase="demand_after_release")
            device_after = _find_device(devices_after, key)
            if not _device_ready(device_after):
                _raise_failure(state, "demand_after_release", "释放后设备不在线/未就绪，无法确认 demand")
            _, _, after_summary = _inspect_demand(state, client, key, device_after,
                                                  phase="demand_after_release")
            after_demand_request = state.last_request
            after_demand_response = state.last_response
            checks["demand_after_release"] = after_summary
            after_vars = {item["var_key"]: item.get("consumers", [])
                          for item in after_summary["variables"]}
            remaining = [var_key for var_key in watch_keys
                         if "temporary" in (after_vars.get(var_key) or [])]
            temporary["temporary_demand_remaining"] = remaining
        except HarnessFailure as exc:
            cleanup_errors.append(exc)
            temporary["temporary_demand_remaining"] = None

        try:
            after_workspace, _ = _check_workspace(state, client, key, checks,
                                                   phase="workspace_after_release")
            unchanged = workspace_config_digest(after_workspace) == baseline_workspace_digest
            temporary["workspace_config_unchanged"] = unchanged
            if not unchanged:
                cleanup_errors.append(HarnessFailure(
                    "workspace_after_release",
                    "临时 watch 释放后 workspace 配置（watch/plots/schemes 等）与基线不一致",
                    request=state.last_request, response=state.last_response,
                ))
        except HarnessFailure as exc:
            cleanup_errors.append(exc)
            temporary["workspace_config_unchanged"] = None

        remaining = temporary.get("temporary_demand_remaining")
        temporary["cleanup_ok"] = (not cleanup_errors and not remaining
                                   and temporary.get("workspace_config_unchanged") is True)
        summary["cleanup"]["temporary_watch"] = {
            "released_keys": list(temporary["released_keys"]),
            "temporary_demand_remaining": remaining,
            "workspace_config_unchanged": temporary.get("workspace_config_unchanged"),
            "ok": temporary["cleanup_ok"],
        }
        if succeeded and cleanup_errors:
            raise cleanup_errors[0]
        if succeeded and remaining:
            raise HarnessFailure(
                "temporary_watch_release",
                f"释放临时 watch 后这些变量仍带 temporary demand：{remaining}",
                request=after_demand_request, response=after_demand_response,
            )
        if succeeded and temporary.get("workspace_config_unchanged") is not True:
            raise HarnessFailure(
                "workspace_after_release",
                "临时 watch 释放后无法确认 workspace 配置保持不变",
                request=state.last_request, response=state.last_response,
            )


def _check_history_error_contracts(state: RunState, client: Any, sid: str | None,
                                   checks: dict[str, Any]) -> None:
    unknown_sid = secrets.token_hex(16)
    while unknown_sid == sid:
        unknown_sid = secrets.token_hex(16)
    phase = "history_unknown_session"
    status, payload = _host_request(state, client, "GET", f"/api/v1/history/sessions/{unknown_sid}",
                                    phase=phase, allowed=(200, 404))
    if status != 404:
        _raise_failure(state, phase, f"未知 session 返回 HTTP {status}，期望 404")
    detail = payload.get("detail") if isinstance(payload, dict) else None
    if not isinstance(detail, str) or not detail:
        _raise_failure(state, phase, "未知 session 的 404 响应缺少 detail")
    checks[phase] = {
        "session_id": unknown_sid,
        "expected_status": 404,
        "status": status,
        "detail": detail,
    }

    phase = "history_page_zero"
    params: dict[str, Any] = {"page": 0, "page_size": 20}
    if sid:
        params["session_id"] = sid
    status, payload = _host_request(state, client, "GET", "/api/v1/history/sessions",
                                    phase=phase, allowed=(200, 422), params=params)
    if status != 422:
        _raise_failure(state, phase, f"history/sessions page=0 返回 HTTP {status}，期望 422")
    detail = payload.get("detail") if isinstance(payload, dict) else None
    if not isinstance(detail, str) or not detail:
        _raise_failure(state, phase, "page=0 的 422 响应缺少 detail")
    checks[phase] = {
        "page": 0,
        "expected_status": 422,
        "status": status,
        "detail": detail,
    }


def _run_host_checks(client: Any, state: RunState, summary: dict[str, Any], args: Any,
                     token: str, record_seconds: float) -> None:
    checks = summary["checks"]
    key, host_revision = _join_edge(state, client, summary["edge"]["url"],
                                    summary["edge"]["edge_id"], args.alias, token, checks)
    _select_device(state, client, key, host_revision, checks)
    _check_host_health(state, client, summary, checks)

    device = _wait_for_device(state, client, key, args.wait_seconds)
    baseline_workspace, _ = _check_workspace(state, client, key, checks)
    baseline_digest = workspace_config_digest(baseline_workspace)
    _, demand_keys, demand_summary = _inspect_demand(state, client, key, device, phase="demand")
    checks["demand"] = demand_summary

    if record_seconds > 0:
        checks["demand_baseline"] = dict(demand_summary)
        _run_record_with_temporary_watch(state, client, key, device, record_seconds,
                                         args.wait_seconds, summary, baseline_digest)
        sid = summary["record"]["session"]["session_id"]
    else:
        if not demand_keys:
            summary["skipped_no_demand"] = True
            checks["latest"] = {
                "skipped_no_demand": True,
                "reason": "当前没有采样需求；只读模式不等待 /latest，并继续检查 devices/workspace/history",
            }
            _check_devices_only(state, client, key, device["session_id"], device["build_id"], checks)
        else:
            latest_entry = _wait_for_latest(state, client, key, demand_summary["session_id"],
                                            args.wait_seconds)
            _verify_latest_devices(state, client, key, latest_entry["session_id"],
                                   demand_summary["build_id"], checks)
        sid, keys, _ = _check_history_readonly(state, client, checks)
        if sid is None:
            summary["skipped_no_history"] = True
        else:
            _check_history_samples(state, client, sid, keys[:2], checks)
            _check_history_segments(state, client, sid, checks)

    _check_history_error_contracts(state, client, sid, checks)


# ---------------------------------------------------------------------------
# CLI / entry point
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="SmartCarDebug Host→Edge 真机只读/短录制 E2E 冒烟脚本",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "示例（仓库根目录，默认只读）：\n"
            "  python tools/e2e_host_edge.py --edge https://192.168.10.152:8765 "
            "--ca _local/pki/ca.crt --token-file _local/pki/pc-host.token\n"
            "  python tools/e2e_host_edge.py --record-seconds 4\n"
            "\n默认读取 _local/pki 下的 CA/token；token 值不会出现在任何输出中。"
        ),
    )
    parser.add_argument("--edge", default=DEFAULT_EDGE,
                        help=f"Edge HTTPS 直连地址（默认 {DEFAULT_EDGE}）")
    parser.add_argument("--ca", default=DEFAULT_CA,
                        help=f"信任的 CA 证书（默认 {DEFAULT_CA}）")
    parser.add_argument("--token-file", default=DEFAULT_TOKEN_FILE,
                        help=f"pc-host 原始 token 文件（默认 {DEFAULT_TOKEN_FILE}；不打印内容）")
    parser.add_argument("--record-seconds", type=float, default=0.0, metavar="N",
                        help="0=只读（默认）；3–5 秒短录制（临时 watch，结束后自动释放）")
    parser.add_argument("--wait-seconds", type=float, default=DEFAULT_WAIT_SECONDS, metavar="N",
                        help=f"等待设备/最新样本/录制索引的超时秒数（默认 {DEFAULT_WAIT_SECONDS:g}）")
    parser.add_argument("--alias", default=DEFAULT_ALIAS,
                        help=f"临时 Host 中该车辆的显示别名（默认 {DEFAULT_ALIAS}）")
    parser.add_argument("--edge-id", default="",
                        help="可选：显式校验 Edge edge_id；默认从 HTTPS health 自动读取")
    return parser


def _print_json(payload: dict[str, Any]) -> None:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass
    sys.stdout.write(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
    sys.stdout.flush()


def run(args: argparse.Namespace) -> int:
    started = time.monotonic()
    state = RunState()
    mode = "read-only" if args.record_seconds == 0 else "short-record"
    summary: dict[str, Any] = {
        "ok": False,
        "mode": mode,
        "edge": {"url": None},
        "host": {"mode": "host", "transport": "in-process FastAPI TestClient"},
        "checks": {},
        "record": None,
        "temporary_watch": None,
        "skipped_no_demand": False,
        "skipped_no_history": False,
        "cleanup": {"host_closed": False},
        "elapsed_ms": 0,
    }
    token = ""
    failure: HarnessFailure | None = None
    keyboard_interrupt = False

    try:
        state.phase = "arguments"
        try:
            edge = normalize_edge_endpoint(args.edge)
            record_seconds = validate_record_seconds(args.record_seconds)
            wait_seconds = validate_positive_seconds("--wait-seconds", args.wait_seconds)
            if not isinstance(args.alias, str) or not 1 <= len(args.alias) <= 255:
                raise ValueError("--alias 必须是 1–255 个字符")
            if args.edge_id and (not isinstance(args.edge_id, str) or len(args.edge_id) > 255):
                raise ValueError("--edge-id 长度不能超过 255")
        except ValueError as exc:
            raise HarnessFailure("arguments", str(exc),
                                 request={"method": "parse", "path": "argv"},
                                 response=None) from exc
        summary["mode"] = "short-record" if record_seconds > 0 else "read-only"
        summary["edge"]["url"] = edge
        summary["requested"] = {
            "record_seconds": record_seconds,
            "wait_seconds": wait_seconds,
            "alias": args.alias,
        }

        ca_path = _resolve_input_path(args.ca)
        token_path = _resolve_input_path(args.token_file)
        if not ca_path.is_file():
            raise HarnessFailure(
                "arguments",
                f"CA 证书不存在或不是文件：{ca_path}",
                request={"method": "read", "path": str(ca_path)},
                response=None,
            )
        if not token_path.is_file():
            raise HarnessFailure(
                "arguments",
                f"token 文件不存在或不是文件：{token_path}",
                request={"method": "read", "path": str(token_path)},
                response=None,
            )
        token = _read_token(token_path)

        edge_health = check_edge_preflight(state, edge, ca_path, token, args.edge_id)
        summary["edge"].update(edge_health)
        summary["edge"]["url"] = edge

        with tempfile.TemporaryDirectory(prefix="smartcar-e2e-") as temp_dir:
            client, host_info = build_host_client(Path(temp_dir) / "host", ca_path, args.alias, state)
            summary["host"].update(host_info)
            entered = False
            try:
                with client:
                    entered = True
                    _run_host_checks(client, state, summary, args, token, record_seconds)
            finally:
                if entered:
                    summary["cleanup"]["host_closed"] = True
    except HarnessFailure as exc:
        failure = exc
    except KeyboardInterrupt:
        keyboard_interrupt = True
        failure = HarnessFailure(
            state.phase,
            "用户中断（已执行停止录制清理；若清理失败见 cleanup）",
            request=state.last_request,
            response=state.last_response,
        )
    except Exception as exc:
        failure = HarnessFailure(
            state.phase or "unexpected",
            f"未预期异常：{type(exc).__name__}: {exc}",
            request=state.last_request,
            response=state.last_response,
        )
    finally:
        if failure is not None:
            summary["ok"] = False
            summary["failed_phase"] = failure.phase
            summary["error"] = failure.as_dict()
            if keyboard_interrupt:
                exit_code = 130
            elif failure.phase == "arguments":
                exit_code = 2
            else:
                exit_code = 1
        else:
            summary["ok"] = True
            exit_code = 0
        summary["elapsed_ms"] = int(round((time.monotonic() - started) * 1000))
        _print_json(redact_value(summary, token))
    return exit_code


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
    args = build_parser().parse_args(argv)
    return run(args)


if __name__ == "__main__":
    raise SystemExit(main())
