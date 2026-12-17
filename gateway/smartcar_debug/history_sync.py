"""PC-side pull/archive client for recording history owned by an Edge gateway.

The Edge gateway remains the recording authority.  This module is a reusable
PC-side *pull* client: it enumerates Edge history (sessions, segments, samples,
events) through the existing read-only HTTP API and copies MCAP segments into
a local archive directory.  It never starts, stops or rewrites recordings and
it never talks to the MCU.

Design constraints (see ``docs/PC端历史同步设计.md``):

* TLS verification is always on for HTTPS.  A private CA can be supplied with
  ``ca_file``; there is deliberately no way to disable certificate or hostname
  verification.
* The pairing token is sent as ``Authorization: Bearer <token>``.  It is never
  logged, written into reports/manifests, or embedded in exception messages.
  Token-carrying plain HTTP is rejected unless the caller explicitly opts in
  for loopback tests (``allow_insecure_http=True``).
* Every history query carries the Edge-facing ``device_id``.  The id is *not*
  the Host-local ``edge-...`` workspace key; use :func:`resolve_device_id` to
  read the Edge ``/api/v1/workspace`` snapshot when in doubt.
* Target the Edge directly for a full archive.  The Host console currently
  proxies ``/api/v1/history/*`` to its Edge but serves
  ``/api/v1/recordings/{filename}`` only from its own local recorder folder;
  it does not proxy remote recording downloads.  A Host may still be used as
  the target for its own locally recorded history (normally loopback-only).
* Redirects and environment HTTP proxies are disabled, so a token cannot be
  forwarded to another host.
* Downloads are written to ``<name>.part``, optionally resumed with ``Range``
  when the server answers ``206``/``Content-Range``, checked for size and any
  available hash, then atomically renamed.  The current Edge recording route
  has no ``Range`` support, so there a retry safely restarts from zero while
  still leaving the ``.part`` file in place for a later server upgrade.
* Server-reported hashes are optional (the current Edge history/recording
  routes do not return one).  When present they are verified and
  ``hash_verified`` is true.  The client always records its own SHA-256 in the
  local manifest.  An existing archived segment is skipped only when its
  current SHA-256 matches the digest recorded in that manifest (or a
  server-supplied digest); a missing digest baseline means re-download, never
  an unverified skip.  ``hash_verified`` stays false when only the local
  manifest baseline was available.
* ``samples.jsonl`` is opt-in: ``include_samples`` defaults to ``False`` so a
  normal archive pulls MCAP segments, metadata and events instead of the
  potentially large samples view.  Pass ``include_samples=True`` (or
  ``sync(include_samples=True)``) when the derived sample snapshot is needed.
* ``SyncReport.ok`` / ``manifest.complete`` only say the pull/archive run
  finished without errors.  They are not a server attestation and must not be
  used on their own as a reason to delete Edge/board originals.

Only the Python standard library is used.  The module does not import the
gateway application and is not wired into ``app.py`` / ``workbench.py`` / the
front end / Codex / MCP by this prototype.
"""

from __future__ import annotations

import base64
from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import http.client
import ipaddress
import json
import logging
import os
from pathlib import Path
import re
import socket
import ssl
import time
from typing import Any, Iterable, Iterator, Mapping
import urllib.error
import urllib.parse
import urllib.request

from . import __version__


LOGGER = logging.getLogger("smartcar_debug.history_sync")

CLIENT_NAME = f"smartcar-debug-history-sync/{__version__}"
API_PREFIX = "/api/v1"
WORKSPACE_PATH = API_PREFIX + "/workspace"
HISTORY_PATHS = {
    "sessions": API_PREFIX + "/history/sessions",
    "segments": API_PREFIX + "/history/segments",
    "samples": API_PREFIX + "/history/samples",
    "events": API_PREFIX + "/history/events",
}
RECORDING_PATH = API_PREFIX + "/recordings/"
ENVELOPE_KEYS = {
    "sessions": "sessions",
    "segments": "segments",
    "samples": "samples",
    "events": "events",
}
#: Requested page sizes must stay within what the Edge routes accept
#: (``History`` clamps to these maxima; larger requests are rejected here).
PAGE_LIMITS = {"sessions": 200, "segments": 500, "samples": 10_000, "events": 1_000}
DEFAULT_PAGE_SIZES = {"sessions": 100, "segments": 100, "samples": 1_000, "events": 500}

DEFAULT_TIMEOUT = 30.0
DEFAULT_RETRIES = 2
DEFAULT_BACKOFF = 0.5
DEFAULT_CHUNK_SIZE = 64 * 1024
MAX_JSON_RESPONSE = 64 * 1024 * 1024
MAX_STATUS_DETAIL = 800
MAX_PAGES = 100_000

#: HTTP statuses worth retrying for idempotent GETs.  409 is what the Host
#: proxy returns while an Edge forward is unavailable (and when the remote
#: device id has not been established yet); 404/422/403 are permanent.
RETRYABLE_STATUSES = frozenset({408, 409, 425, 429})
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_HASH_LENGTHS = {"sha256": 64, "md5": 32}
_WINDOWS_RESERVED = frozenset(
    {"CON", "PRN", "AUX", "NUL"}
    | {f"COM{index}" for index in range(1, 10)}
    | {f"LPT{index}" for index in range(1, 10)}
)
# ASCII-safe path components: real Edge session ids are 32 hex characters and
# recorder segment names are ``<session>-NNNN.mcap`` (optionally ``.incomplete``).
_SAFE_COMPONENT_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._-]*$")
_SEGMENT_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*\.mcap(?:\.incomplete)?$")
_BEARER_TEXT_RE = re.compile(r"(?i)\bBearer\s+[^\s,;\"']+")
_CONTENT_RANGE_RE = re.compile(r"^bytes\s+(\d+)-(\d+)/(\d+|\*)$")


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


class HistorySyncError(Exception):
    """Base class for expected HistorySync failures (message is token-safe)."""


class HistorySyncConfigError(HistorySyncError, ValueError):
    """Invalid client configuration (URL, CA, token, destination, sizes)."""


class HistorySyncPathError(HistorySyncError, ValueError):
    """A server-supplied name or archive path would escape its directory."""


class HistorySyncProtocolError(HistorySyncError):
    """The server answered with an unexpected or incomplete envelope."""


class HistorySyncHTTPError(HistorySyncError):
    """The server answered with a non-success HTTP status."""

    def __init__(self, status: int, method: str, path: str, *, detail: str = "",
                 retryable: bool = False, attempts: int = 1,
                 retry_after: float | None = None):
        self.status = status
        self.method = method
        self.path = path
        self.detail = detail
        self.retryable = retryable
        self.attempts = attempts
        self.retry_after = retry_after
        message = f"{method} {path} 返回 HTTP {status}"
        if detail:
            message += f"：{detail}"
        super().__init__(message)


class HistorySyncTransportError(HistorySyncError):
    """Connection/TLS/read failure.  ``retryable`` marks transient failures."""

    def __init__(self, message: str, *, retryable: bool = True, attempts: int = 1):
        self.retryable = retryable
        self.attempts = attempts
        super().__init__(message)


class HistorySyncIncompleteError(HistorySyncTransportError):
    """The download ended short of its expected size; ``.part`` is retained."""


class HistorySyncIntegrityError(HistorySyncError):
    """Size or hash did not match.  The final file is never promoted."""

    def __init__(self, message: str, *, retryable: bool = True):
        self.retryable = retryable
        super().__init__(message)


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _is_number(value: Any) -> bool:
    return type(value) in (int, float)


def _is_loopback_host(host: str) -> bool:
    host = (host or "").strip().lower().rstrip(".")
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _safe_component(value: Any, label: str) -> str:
    """Validate one archive path component (session id, device id)."""

    if not isinstance(value, str) or not value:
        raise HistorySyncPathError(f"{label} 必须是非空字符串")
    if len(value) > 200:
        raise HistorySyncPathError(f"{label} 过长，不能用作归档目录名")
    if value in {".", ".."}:
        raise HistorySyncPathError(f"{label} 不能是 . 或 ..")
    if not _SAFE_COMPONENT_RE.fullmatch(value) or value.endswith("."):
        raise HistorySyncPathError(
            f"{label} 含不允许的字符（只允许 ASCII 字母、数字、._-，且不能以 . 结尾）")
    if value.split(".", 1)[0].upper() in _WINDOWS_RESERVED:
        raise HistorySyncPathError(f"{label} 是保留设备名，拒绝用作目录名")
    return value


def safe_segment_filename(name: Any) -> str:
    """Return *name* if it is a safe single MCAP basename, else raise.

    Server-provided segment names are untrusted input.  Absolute paths, drive
    prefixes, ``..`` components, slashes/backslashes, control characters,
    Windows reserved device names and non-MCAP suffixes are all rejected rather
    than silently normalized, so traversal attempts fail closed.
    """

    if not isinstance(name, str) or not name:
        raise HistorySyncPathError("分段文件名必须是非空字符串")
    if len(name) > 200:
        raise HistorySyncPathError("分段文件名过长（最多 200 字符）")
    if name in {".", ".."} or "/" in name or "\\" in name or "\x00" in name:
        raise HistorySyncPathError(f"分段文件名包含路径成分，拒绝：{name!r}")
    if any(ord(char) < 0x20 or ord(char) == 0x7F for char in name):
        raise HistorySyncPathError("分段文件名包含控制字符，拒绝")
    if not _SEGMENT_NAME_RE.fullmatch(name):
        raise HistorySyncPathError(
            "分段文件名必须是单个 *.mcap 或 *.mcap.incomplete 文件（ASCII 字母、数字、._-）")
    if name.split(".", 1)[0].upper() in _WINDOWS_RESERVED:
        raise HistorySyncPathError("分段文件名是 Windows 保留设备名，拒绝")
    return name


def _ensure_within(root: Path, target: Path) -> Path:
    """Return *target* if its resolved path stays under *root*."""

    root_resolved = Path(root).resolve()
    target_resolved = Path(target).resolve()
    try:
        target_resolved.relative_to(root_resolved)
    except ValueError:
        raise HistorySyncPathError("归档目标路径越过目标目录，拒绝写入") from None
    return target


def _safe_unlink(path: Path) -> None:
    try:
        path.unlink()
    except FileNotFoundError:
        pass
    except OSError:
        LOGGER.debug("无法删除临时文件 %s", path.name, exc_info=True)


def _int_header(headers: Any, name: str) -> int | None:
    if headers is None:
        return None
    value = headers.get(name)
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        parsed = int(text)
    except ValueError:
        raise HistorySyncProtocolError(f"响应头 {name} 不是整数") from None
    if parsed < 0:
        raise HistorySyncProtocolError(f"响应头 {name} 不能为负数")
    return parsed


def _retry_after(headers: Any) -> float | None:
    if headers is None:
        return None
    value = headers.get("Retry-After")
    if value is None:
        return None
    try:
        seconds = float(str(value).strip())
    except (TypeError, ValueError):
        return None
    if seconds < 0:
        return None
    return min(seconds, 30.0)


def _parse_hash_value(algorithm: str, value: Any, *, label: str) -> tuple[str, str] | None:
    """Normalize a hex digest for a supported algorithm (others are ignored)."""

    if not isinstance(algorithm, str) or not isinstance(value, str):
        raise HistorySyncProtocolError(f"{label} 的哈希值必须是字符串")
    algo = algorithm.strip().lower().replace("-", "").replace("_", "")
    if algo not in _HASH_LENGTHS:
        return None
    text = value.strip().lower()
    if len(text) != _HASH_LENGTHS[algo] or any(ch not in "0123456789abcdef" for ch in text):
        raise HistorySyncProtocolError(f"{label} 的 {algo} 值不是有效的十六进制摘要")
    return algo, text


def _manifest_sha256(value: Any) -> str:
    """Return a normalized SHA-256 from a manifest entry, else ``""``.

    A missing or malformed manifest digest is treated as "no baseline": the
    corresponding segment is re-downloaded instead of being skipped.
    """

    if not isinstance(value, str) or not value.strip():
        return ""
    try:
        parsed = _parse_hash_value("sha256", value, label="manifest.sha256")
    except HistorySyncProtocolError:
        return ""
    return parsed[1] if parsed is not None else ""


def _add_hash(result: dict[str, str], algorithm: str, value: Any, *, label: str) -> None:
    parsed = _parse_hash_value(algorithm, value, label=label)
    if parsed is None:
        return
    algo, digest = parsed
    previous = result.get(algo)
    if previous is not None and previous != digest:
        raise HistorySyncProtocolError(f"{label} 为 {algo} 给出了两个不同的值")
    result[algo] = digest


def segment_hashes(item: Mapping[str, Any]) -> dict[str, str]:
    """Extract optional SHA-256/MD5 hints from a segment listing item.

    The current Edge ``History`` segments do not include a hash, so an empty
    dict is the normal result.  Supported shapes (all optional):

    * ``sha256`` / ``md5`` / ``sha256_hex`` / ``md5_hex``: bare hex digest;
    * ``hashes``: ``{"sha256": "...", "md5": "..."}``;
    * ``hash`` / ``checksum`` / ``content_hash`` / ``digest``:
      ``"sha256:<hex>"``, ``"md5:<hex>"`` or a bare 64/32-char hex digest.
    """

    if not isinstance(item, Mapping):
        raise HistorySyncProtocolError("分段条目必须是对象")
    result: dict[str, str] = {}
    for key, algo in (("sha256", "sha256"), ("sha_256", "sha256"), ("sha256_hex", "sha256"),
                      ("md5", "md5"), ("md5_hex", "md5")):
        value = item.get(key)
        if value not in (None, ""):
            _add_hash(result, algo, value, label=key)
    hashes = item.get("hashes")
    if hashes is not None:
        if not isinstance(hashes, Mapping):
            raise HistorySyncProtocolError("hashes 必须是对象")
        for algo, value in hashes.items():
            if value not in (None, ""):
                _add_hash(result, str(algo), value, label=f"hashes.{algo}")
    for key in ("hash", "checksum", "content_hash", "digest"):
        value = item.get(key)
        if value in (None, ""):
            continue
        if not isinstance(value, str):
            raise HistorySyncProtocolError(f"{key} 必须是字符串")
        text = value.strip()
        if ":" in text:
            algo, _, digest = text.partition(":")
            _add_hash(result, algo, digest, label=key)
        elif len(text) in _HASH_LENGTHS.values():
            _add_hash(result, "sha256" if len(text) == 64 else "md5", text, label=key)
        else:
            raise HistorySyncProtocolError(f"{key} 格式无效（应为 sha256:<hex> 或 md5:<hex>）")
    return result


def _decode_base64_digest(value: str) -> str | None:
    text = value.strip()
    if len(text) in _HASH_LENGTHS.values() and all(ch in "0123456789abcdefABCDEF" for ch in text):
        return text.lower()
    try:
        raw = base64.b64decode(text.encode("ascii"), validate=True)
    except (ValueError, UnicodeEncodeError):
        return None
    return raw.hex()


def response_hashes(headers: Any) -> dict[str, str]:
    """Extract optional integrity hints from download response headers.

    Supported: ``X-Content-SHA256`` / ``X-Checksum-SHA256`` (hex),
    ``Content-MD5`` (base64 or hex), and RFC ``Content-Digest`` / ``Digest``
    entries for ``sha-256``/``md5``.  Malformed values for a supported digest
    are an error rather than silently skipped.
    """

    result: dict[str, str] = {}
    if headers is None:
        return result
    for name in ("X-Content-SHA256", "X-Checksum-SHA256"):
        value = headers.get(name)
        if value not in (None, ""):
            _add_hash(result, "sha256", value, label=name)
    for name in ("X-Content-MD5", "X-Checksum-MD5"):
        value = headers.get(name)
        if value not in (None, ""):
            _add_hash(result, "md5", value, label=name)
    value = headers.get("Content-MD5")
    if value not in (None, ""):
        decoded = _decode_base64_digest(str(value))
        if decoded is None or len(decoded) != 32:
            raise HistorySyncProtocolError("Content-MD5 不是有效的 base64/十六进制 MD5")
        _add_hash(result, "md5", decoded, label="Content-MD5")
    for name in ("Content-Digest", "Digest"):
        value = headers.get(name)
        if value in (None, ""):
            continue
        for part in str(value).split(","):
            if "=" not in part:
                raise HistorySyncProtocolError(f"{name} 格式无效")
            algo, _, digest = part.partition("=")
            algo_norm = algo.strip().lower().replace("-", "").replace("_", "")
            if algo_norm not in _HASH_LENGTHS:
                continue
            decoded = _decode_base64_digest(digest.strip().strip(":"))
            if decoded is None or len(decoded) != _HASH_LENGTHS[algo_norm]:
                raise HistorySyncProtocolError(f"{name} 的 {algo.strip()} 值无效")
            _add_hash(result, algo_norm, decoded, label=name)
    return result


def _merge_hashes(metadata: Mapping[str, str], headers: Mapping[str, str]) -> dict[str, str]:
    merged = dict(metadata)
    for algo, digest in headers.items():
        previous = merged.get(algo)
        if previous is not None and previous != digest:
            raise HistorySyncIntegrityError(
                f"分段元数据与下载响应头给出的 {algo} 不一致：{previous} != {digest}")
        merged[algo] = digest
    return merged


def _metadata_size(item: Mapping[str, Any]) -> int | None:
    for key in ("size_bytes", "size"):
        value = item.get(key)
        if type(value) is int and value >= 0:
            return value
    return None


def _clean_params(params: Mapping[str, Any] | None) -> dict[str, str]:
    """Convert query values to what the FastAPI routes accept."""

    result: dict[str, str] = {}
    for key, value in (params or {}).items():
        if value is None:
            continue
        if isinstance(value, bool):
            result[key] = "true" if value else "false"
        elif isinstance(value, (list, tuple)):
            joined = ",".join(str(item) for item in value if item is not None and str(item) != "")
            if joined:
                result[key] = joined
        elif isinstance(value, str):
            if value != "":
                result[key] = value
        else:
            result[key] = str(value)
    return result


def _atomic_write_json(path: Path, value: Any) -> None:
    """Write JSON to ``<name>.tmp``, fsync, then atomically replace."""

    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".tmp")
    try:
        with temp.open("w", encoding="utf-8", newline="\n") as stream:
            json.dump(value, stream, ensure_ascii=False, indent=2, sort_keys=False)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
    except OSError as exc:
        _safe_unlink(temp)
        raise HistorySyncError(f"无法写入归档文件 {path.name}：{exc.strerror or exc}") from None
    except BaseException:
        _safe_unlink(temp)
        raise


# ---------------------------------------------------------------------------
# HTTP plumbing
# ---------------------------------------------------------------------------


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse redirects instead of forwarding a Bearer token elsewhere."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D401
        return None


class _Http:
    """One authenticated, certificate-verifying, proxy-free HTTP endpoint."""

    def __init__(self, base_url: str, *, ca_file: Any = None, token: str | None = "",
                 timeout: float = DEFAULT_TIMEOUT, retries: int = DEFAULT_RETRIES,
                 backoff: float = DEFAULT_BACKOFF, allow_insecure_http: bool = False,
                 max_json_bytes: int = MAX_JSON_RESPONSE):
        if not isinstance(base_url, str) or not base_url.strip():
            raise HistorySyncConfigError("base_url 必须是非空字符串")
        text = base_url.strip()
        if any(ch.isspace() or ord(ch) < 0x20 for ch in text):
            raise HistorySyncConfigError("base_url 不能包含空白或控制字符")
        try:
            parsed = urllib.parse.urlsplit(text)
            port = parsed.port  # noqa: F841 - validates the port number
        except ValueError as exc:
            raise HistorySyncConfigError(f"base_url 无效：{exc}") from None
        if parsed.scheme not in ("http", "https"):
            raise HistorySyncConfigError("base_url 必须以 https:// 或 http:// 开头")
        if parsed.username is not None or parsed.password is not None:
            raise HistorySyncConfigError("base_url 不能包含用户名或密码")
        if not parsed.hostname:
            raise HistorySyncConfigError("base_url 缺少主机名")
        if parsed.path not in ("", "/") or parsed.query or parsed.fragment:
            raise HistorySyncConfigError(
                "base_url 只填写到端口（例如 https://edge.local:8765），不要带 /api/v1、查询或片段")
        if parsed.scheme == "http":
            if not _is_loopback_host(parsed.hostname):
                raise HistorySyncConfigError("HTTP 仅允许用于本机回环预览；远程 Edge 必须使用 HTTPS")
            if token and not allow_insecure_http:
                raise HistorySyncConfigError(
                    "拒绝通过明文 HTTP 发送 Bearer token；请使用 HTTPS（本地测试可显式 allow_insecure_http=True）")
        if type(allow_insecure_http) is not bool:
            raise HistorySyncConfigError("allow_insecure_http 必须是布尔值")
        if token is None:
            token = ""
        if not isinstance(token, str):
            raise HistorySyncConfigError("token 必须是字符串")
        if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in token):
            raise HistorySyncConfigError("token 不能包含控制字符或换行")
        if token != token.strip():
            raise HistorySyncConfigError("token 不能包含首尾空白")
        if len(token) > 4096:
            raise HistorySyncConfigError("token 过长")
        if not _is_number(timeout) or not (0 < timeout <= 600):
            raise HistorySyncConfigError("timeout 必须在 0–600 秒之间")
        if type(retries) is not int or not (0 <= retries <= 20):
            raise HistorySyncConfigError("retries 必须是 0–20 的整数")
        if not _is_number(backoff) or not (0 <= backoff <= 30):
            raise HistorySyncConfigError("backoff 必须在 0–30 秒之间")
        if type(max_json_bytes) is not int or max_json_bytes < 1024:
            raise HistorySyncConfigError("max_json_bytes 必须是不小于 1024 的整数")

        self.base_url = text.rstrip("/")
        self.token = token
        self.timeout = float(timeout)
        self.retries = retries
        self.backoff = float(backoff)
        self.max_json_bytes = max_json_bytes

        ssl_context = None
        if parsed.scheme == "https":
            if ca_file is not None and str(ca_file) != "":
                ca_path = Path(ca_file).expanduser()
                try:
                    if not ca_path.is_file():
                        raise HistorySyncConfigError(f"CA 文件不存在或不可读：{ca_path}")
                except OSError as exc:
                    raise HistorySyncConfigError(f"CA 文件不可读：{exc}") from None
                try:
                    ssl_context = ssl.create_default_context(cafile=str(ca_path))
                except (ssl.SSLError, OSError) as exc:
                    raise HistorySyncConfigError(f"无法加载 CA 文件：{exc}") from None
            else:
                ssl_context = ssl.create_default_context()
            # create_default_context already sets CERT_REQUIRED and
            # check_hostname=True.  Never relax those.
            ssl_context.verify_mode = ssl.CERT_REQUIRED
            ssl_context.check_hostname = True
        elif ca_file not in (None, ""):
            raise HistorySyncConfigError("ca_file 仅用于 HTTPS 连接")
        self._ssl_context = ssl_context
        self._ca_file = str(ca_file) if ca_file not in (None, "") else ""

        handlers: list[Any] = [urllib.request.ProxyHandler({}), _NoRedirectHandler()]
        if ssl_context is not None:
            handlers.append(urllib.request.HTTPSHandler(context=ssl_context))
        self._opener = urllib.request.build_opener(*handlers)

    # -- redaction / errors -------------------------------------------------

    def redact(self, text: Any) -> str:
        value = str(text)
        if self.token:
            value = value.replace(self.token, "***")
        return _BEARER_TEXT_RE.sub("Bearer ***", value)

    def retryable_status(self, status: int) -> bool:
        return status in RETRYABLE_STATUSES or 500 <= status <= 599

    def error_detail(self, exc: urllib.error.HTTPError) -> str:
        raw = b""
        try:
            raw = exc.read(64 * 1024)
        except Exception:
            raw = b""
        try:
            exc.close()
        except Exception:
            pass
        if not raw:
            return ""
        text = raw.decode("utf-8", "replace")
        detail = text
        try:
            payload = json.loads(text)
        except ValueError:
            payload = None
        if isinstance(payload, dict):
            for key in ("detail", "message", "error"):
                if key in payload:
                    value = payload[key]
                    detail = value if isinstance(value, str) else json.dumps(
                        value, ensure_ascii=False, separators=(",", ":"))
                    break
        detail = " ".join(str(detail).split())
        return self.redact(detail)[:MAX_STATUS_DETAIL]

    def transport_error(self, exc: BaseException, path: str, attempts: int) -> HistorySyncError:
        tls = self._tls_error(exc)
        if tls is not None:
            if isinstance(tls, ssl.SSLCertVerificationError):
                label = "TLS 证书校验失败（不会跳过校验）"
            else:
                label = "TLS 握手失败"
            message = f"{label}：{type(tls).__name__}: {self.redact(str(tls))}"
            return HistorySyncTransportError(message, retryable=False, attempts=attempts)
        reason = getattr(exc, "reason", exc)
        message = (f"无法访问 {self.base_url}（GET {path}，尝试 {attempts} 次）："
                   f"{type(reason).__name__}: {self.redact(str(reason))}")
        return HistorySyncTransportError(message, retryable=True, attempts=attempts)

    @staticmethod
    def _tls_error(exc: BaseException) -> ssl.SSLError | None:
        current: BaseException | None = exc
        for _ in range(6):
            if current is None:
                break
            if isinstance(current, ssl.SSLError):
                return current
            reason = getattr(current, "reason", None)
            if isinstance(reason, ssl.SSLError):
                return reason
            current = current.__cause__ or current.__context__
        return None

    # -- requests -----------------------------------------------------------

    def url(self, path: str, params: Mapping[str, Any] | None = None) -> str:
        url = self.base_url + path
        query = _clean_params(params)
        if query:
            url += "?" + urllib.parse.urlencode(query)
        return url

    def _request(self, url: str, *, accept: str, extra_headers: Mapping[str, str] | None = None):
        headers = {
            "Accept": accept,
            "Accept-Encoding": "identity",
            "User-Agent": CLIENT_NAME,
        }
        if extra_headers:
            headers.update(extra_headers)
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        request = urllib.request.Request(url, headers=headers, method="GET")
        return self._opener.open(request, timeout=self.timeout)

    def sleep_backoff(self, attempt: int, retry_after: float | None = None) -> None:
        delay = self.backoff * (2 ** max(0, attempt - 1))
        if retry_after is not None:
            delay = max(delay, min(retry_after, 30.0))
        delay = min(delay, 60.0)
        if delay > 0:
            time.sleep(delay)

    def request_json(self, path: str, params: Mapping[str, Any] | None = None) -> dict[str, Any]:
        url = self.url(path, params)
        attempts = 0
        raw = b""
        while True:
            attempts += 1
            try:
                with self._request(url, accept="application/json") as response:
                    raw = response.read(self.max_json_bytes + 1)
                break
            except urllib.error.HTTPError as exc:
                status = int(exc.code)
                retry_after = _retry_after(exc.headers)
                detail = self.error_detail(exc)
                retryable = self.retryable_status(status)
                LOGGER.info("GET %s -> HTTP %s（第 %d 次尝试）", path, status, attempts)
                if retryable and attempts <= self.retries:
                    self.sleep_backoff(attempts, retry_after)
                    continue
                raise HistorySyncHTTPError(
                    status, "GET", path, detail=detail, retryable=retryable,
                    attempts=attempts, retry_after=retry_after) from None
            except (urllib.error.URLError, http.client.HTTPException, OSError, TimeoutError) as exc:
                error = self.transport_error(exc, path, attempts)
                retryable = getattr(error, "retryable", False)
                if isinstance(error, HistorySyncTransportError) and retryable and attempts <= self.retries:
                    LOGGER.info("GET %s 失败（第 %d 次尝试），准备重试：%s", path, attempts, error)
                    self.sleep_backoff(attempts)
                    continue
                raise error from None
        if len(raw) > self.max_json_bytes:
            raise HistorySyncProtocolError(f"GET {path} 的 JSON 响应超过 {self.max_json_bytes} 字节上限")
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise HistorySyncProtocolError(f"GET {path} 返回了非 JSON 响应：{exc}") from None
        if not isinstance(data, dict):
            raise HistorySyncProtocolError(f"GET {path} 的 JSON 顶层必须是对象")
        return data

    def open_download(self, filename: str, *, range_start: int = 0):
        """Open one download attempt; HTTP errors propagate to the caller."""

        path = RECORDING_PATH + urllib.parse.quote(filename, safe="")
        headers: dict[str, str] = {}
        if range_start > 0:
            headers["Range"] = f"bytes={range_start}-"
        return self._request(self.base_url + path, accept="application/octet-stream",
                             extra_headers=headers)


# ---------------------------------------------------------------------------
# Public result types
# ---------------------------------------------------------------------------


@dataclass
class SegmentDownload:
    """Outcome of one :meth:`HistorySync.download_segment` call."""

    filename: str
    path: str
    session_id: str | None
    status: str  # "downloaded" | "skipped"
    size: int
    sha256: str
    md5: str = ""
    #: True only when a digest supplied by the server (listing/headers) matched.
    hash_verified: bool = False
    #: True when the content matched the SHA-256 recorded in the local manifest.
    manifest_hash_verified: bool = False
    #: Digest anchor used for the verified skip/download: "server" | "manifest" | "none".
    hash_source: str = "none"
    attempts: int = 0
    expected_size: int | None = None

    @property
    def skipped(self) -> bool:
        return self.status == "skipped"

    def to_dict(self) -> dict[str, Any]:
        return dict(filename=self.filename, path=self.path, session_id=self.session_id,
                    status=self.status, size=self.size, sha256=self.sha256, md5=self.md5,
                    hash_verified=self.hash_verified,
                    manifest_hash_verified=self.manifest_hash_verified,
                    hash_source=self.hash_source, attempts=self.attempts,
                    expected_size=self.expected_size)


@dataclass
class SegmentResult:
    """Per-segment result inside a sync report."""

    session_id: str
    name: str
    status: str  # "downloaded" | "skipped" | "failed"
    path: str = ""
    size: int = 0
    sha256: str = ""
    hash_verified: bool = False
    manifest_hash_verified: bool = False
    hash_source: str = "none"
    attempts: int = 0
    error: str = ""
    error_type: str = ""

    def to_dict(self) -> dict[str, Any]:
        return dict(session_id=self.session_id, name=self.name, status=self.status,
                    path=self.path, size=self.size, sha256=self.sha256,
                    hash_verified=self.hash_verified,
                    manifest_hash_verified=self.manifest_hash_verified,
                    hash_source=self.hash_source, attempts=self.attempts,
                    error=self.error, error_type=self.error_type)


@dataclass
class SessionReport:
    """Result for one recording session."""

    session_id: str
    directory: str
    status: str = "failed"  # "complete" | "partial" | "failed"
    segments: list[SegmentResult] = field(default_factory=list)
    events: dict[str, Any] | None = None
    samples: dict[str, Any] | None = None
    errors: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return dict(session_id=self.session_id, directory=self.directory, status=self.status,
                    segments=[item.to_dict() for item in self.segments],
                    events=self.events, samples=self.samples, errors=self.errors)


@dataclass
class SyncReport:
    """Aggregate outcome of :meth:`HistorySync.sync` (safe to serialize)."""

    device_id: str
    base_url: str
    destination: str
    started_at: str
    finished_at: str = ""
    sessions: list[SessionReport] = field(default_factory=list)
    errors: list[dict[str, Any]] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.errors and all(item.status == "complete" for item in self.sessions)

    @property
    def integrity(self) -> dict[str, Any]:
        """Digest-verification summary for archived segments.

        ``ok`` only says the pull/archive run completed without errors.  This
        block keeps the three anchors distinct: a digest supplied by the
        server, the local SHA-256 baseline recorded in the first archive
        manifest, and a fresh download with no prior baseline (``none``).
        """

        segments = [segment for session in self.sessions for segment in session.segments]
        archived = [item for item in segments if item.status in ("downloaded", "skipped")]
        failed = [item for item in segments if item.status == "failed"]
        server = sum(1 for item in archived if item.hash_verified)
        manifest = sum(1 for item in archived
                       if not item.hash_verified and item.manifest_hash_verified)
        unverified = len(archived) - server - manifest
        skipped_without_digest = sum(
            1 for item in archived
            if item.status == "skipped" and not (item.hash_verified or item.manifest_hash_verified))
        return {
            "segments": len(archived),
            "server_hash_verified": server,
            "manifest_hash_verified": manifest,
            "unverified_segments": unverified,
            "skipped_without_digest": skipped_without_digest,
            "failed_segments": len(failed),
            "all_server_hash_verified": bool(archived) and not failed and server == len(archived),
            "all_digest_verified": bool(archived) and not failed and unverified == 0,
        }

    def counts(self) -> dict[str, Any]:
        segments = [segment for session in self.sessions for segment in session.segments]
        events = [session.events for session in self.sessions if session.events]
        samples = [session.samples for session in self.sessions if session.samples]

        def snapshot_summary(entries: list[dict[str, Any]]) -> dict[str, Any]:
            return dict(
                sessions_archived=sum(1 for item in entries if item.get("status") == "archived"),
                sessions_skipped=sum(1 for item in entries if item.get("status") == "skipped"),
                sessions_failed=sum(1 for item in entries if item.get("status") == "failed"),
                items=sum(int(item.get("count") or 0) for item in entries),
            )

        return {
            "sessions": {
                "total": len(self.sessions),
                "complete": sum(1 for item in self.sessions if item.status == "complete"),
                "partial": sum(1 for item in self.sessions if item.status == "partial"),
                "failed": sum(1 for item in self.sessions if item.status == "failed"),
            },
            "segments": {
                "downloaded": sum(1 for item in segments if item.status == "downloaded"),
                "skipped": sum(1 for item in segments if item.status == "skipped"),
                "failed": sum(1 for item in segments if item.status == "failed"),
                "bytes_downloaded": sum(item.size for item in segments if item.status == "downloaded"),
            },
            "events": snapshot_summary(events),
            "samples": snapshot_summary(samples),
        }

    def to_dict(self) -> dict[str, Any]:
        return dict(schema=1, device_id=self.device_id, base_url=self.base_url,
                    destination=self.destination, started_at=self.started_at,
                    finished_at=self.finished_at, ok=self.ok, counts=self.counts(),
                    integrity=self.integrity,
                    sessions=[item.to_dict() for item in self.sessions],
                    errors=self.errors)


# ---------------------------------------------------------------------------
# HistorySync
# ---------------------------------------------------------------------------


class HistorySync:
    """Pull and archive Edge recording history into a PC directory.

    Parameters
    ----------
    base_url:
        Edge gateway root, e.g. ``https://192.168.1.20:8765``.  Do not append
        ``/api/v1``.  Use the Edge directly for an archive: the current Host
        proxies ``/history/*`` but not ``/recordings/{filename}``, so pointing
        this client at a Host would download from the Host's local folder and
        miss remote Edge recordings.  (A Host archiving its own local recorder
        is the only Host use case, and is normally loopback-only.)
    device_id:
        Edge-facing device id used for every ``/history/*`` query.  Resolve it
        with :func:`resolve_device_id` if it is not known.
    destination:
        Local archive root.  Files are written under
        ``<destination>/<device_id>/sessions/<session_id>/``.
    ca_file:
        Optional PEM CA used to verify the Edge certificate.  Without it the
        operating-system trust store is used.  Verification is never disabled.
    token:
        Edge pairing token (sent only as a Bearer header; never logged/stored).
    """

    def __init__(self, base_url: str, *, device_id: str, destination: Any,
                 ca_file: Any = None, token: str | None = "",
                 timeout: float = DEFAULT_TIMEOUT, retries: int = DEFAULT_RETRIES,
                 backoff: float = DEFAULT_BACKOFF, chunk_size: int = DEFAULT_CHUNK_SIZE,
                 page_sizes: Mapping[str, int] | None = None,
                 include_samples: bool = False, include_events: bool = True,
                 include_incomplete: bool = False, include_corrupt: bool = True,
                 allow_insecure_http: bool = False):
        self._http = _Http(base_url, ca_file=ca_file, token=token, timeout=timeout,
                           retries=retries, backoff=backoff,
                           allow_insecure_http=allow_insecure_http)
        self.base_url = self._http.base_url
        self.device_id = _safe_component(device_id, "device_id")
        if destination is None or (isinstance(destination, str) and not destination.strip()):
            raise HistorySyncConfigError("destination 必须是非空目录路径")
        try:
            resolved = Path(destination).expanduser().resolve()
        except (OSError, RuntimeError) as exc:
            raise HistorySyncConfigError(f"destination 无效：{exc}") from None
        if resolved.exists() and not resolved.is_dir():
            raise HistorySyncConfigError("destination 已存在但不是目录")
        self.destination = resolved
        if type(chunk_size) is not int or not (1024 <= chunk_size <= 4 * 1024 * 1024):
            raise HistorySyncConfigError("chunk_size 必须在 1024–4194304 字节之间")
        self.chunk_size = chunk_size
        if type(include_samples) is not bool or type(include_events) is not bool:
            raise HistorySyncConfigError("include_samples/include_events 必须是布尔值")
        if type(include_incomplete) is not bool or type(include_corrupt) is not bool:
            raise HistorySyncConfigError("include_incomplete/include_corrupt 必须是布尔值")
        self.include_samples = include_samples
        self.include_events = include_events
        self.include_incomplete = include_incomplete
        self.include_corrupt = include_corrupt
        self.page_sizes = self._validate_page_sizes(page_sizes)

    def __repr__(self) -> str:
        return (f"HistorySync(base_url={self.base_url!r}, device_id={self.device_id!r}, "
                f"destination={str(self.destination)!r}, "
                f"token={'***' if self._http.token else '<none>'})")

    @staticmethod
    def _validate_page_sizes(page_sizes: Mapping[str, int] | None) -> dict[str, int]:
        sizes = dict(DEFAULT_PAGE_SIZES)
        if page_sizes is not None:
            if not isinstance(page_sizes, Mapping):
                raise HistorySyncConfigError("page_sizes 必须是 {资源: 页大小} 映射")
            for resource, value in page_sizes.items():
                if resource not in sizes:
                    raise HistorySyncConfigError(f"page_sizes 含未知资源：{resource}")
                if type(value) is not int or not (1 <= value <= PAGE_LIMITS[resource]):
                    raise HistorySyncConfigError(
                        f"page_sizes[{resource}] 必须在 1–{PAGE_LIMITS[resource]} 之间")
                sizes[resource] = value
        return sizes

    # -- paths ---------------------------------------------------------------

    @property
    def device_root(self) -> Path:
        root = self.destination / self.device_id
        return _ensure_within(self.destination, root)

    def session_dir(self, session_id: str) -> Path:
        """Archive directory for one session; rejects unsafe ids."""

        sid = _safe_component(session_id, "session_id")
        directory = self.device_root / "sessions" / sid
        return _ensure_within(self.device_root, directory)

    # -- paginated history queries ------------------------------------------

    def _iter_resource(self, resource: str, *, filters: Mapping[str, Any] | None = None,
                       order: str = "asc", max_items: int | None = None) -> Iterator[dict[str, Any]]:
        if resource not in HISTORY_PATHS:
            raise HistorySyncConfigError(f"未知历史资源：{resource}")
        if order not in ("asc", "desc"):
            raise HistorySyncConfigError("order 只能是 asc 或 desc")
        if max_items is not None and (type(max_items) is not int or max_items < 1):
            raise HistorySyncConfigError("max_items 必须是正整数或 None")
        path = HISTORY_PATHS[resource]
        key = ENVELOPE_KEYS[resource]
        page_size = self.page_sizes[resource]
        base: dict[str, Any] = dict(filters or {})
        # Single-device client: never accidentally query every edge device.
        base["device_id"] = self.device_id
        base["order"] = order
        page = 1
        yielded = 0
        while True:
            if page > MAX_PAGES:
                raise HistorySyncProtocolError(f"GET {path} 分页超过 {MAX_PAGES} 页，已中止")
            query = dict(base)
            query["page"] = page
            query["page_size"] = page_size
            envelope = self._http.request_json(path, query)
            items = envelope.get(key)
            if not isinstance(items, list):
                raise HistorySyncProtocolError(f"GET {path} 响应缺少 {key} 列表")
            for item in items:
                if not isinstance(item, dict):
                    raise HistorySyncProtocolError(f"GET {path} 的 {key} 条目不是对象")
                yield item
                yielded += 1
                if max_items is not None and yielded >= max_items:
                    return
            LOGGER.info("分页 %s page=%d：%d 条（本页）", resource, page, len(items))
            has_more = envelope.get("has_more")
            if has_more is None:
                total = envelope.get("total")
                if type(total) is not int:
                    raise HistorySyncProtocolError(
                        f"GET {path} 既没有 has_more 也没有 total，无法确认分页完整")
                reported_size = envelope.get("page_size")
                size = reported_size if type(reported_size) is int and reported_size > 0 else page_size
                has_more = page * size < total
            if not isinstance(has_more, bool):
                raise HistorySyncProtocolError(f"GET {path} 的 has_more 不是布尔值")
            if not has_more:
                break
            if not items:
                raise HistorySyncProtocolError(f"GET {path} 声称 has_more=true 但本页为空")
            page += 1

    def iter_sessions(self, *, build_id: str | None = None, session_id: str | None = None,
                      status: str | None = None, incomplete: bool | None = None,
                      origin: str | None = None, from_ms: int | None = None,
                      to_ms: int | None = None, order: str = "asc",
                      max_items: int | None = None) -> Iterator[dict[str, Any]]:
        """Page through ``/api/v1/history/sessions`` for this device."""

        filters = dict(build_id=build_id, session_id=session_id, status=status,
                       incomplete=incomplete, origin=origin, from_ms=from_ms, to_ms=to_ms)
        yield from self._iter_resource("sessions", filters=filters, order=order,
                                       max_items=max_items)

    def iter_segments(self, *, session_id: str | None = None, build_id: str | None = None,
                      include_incomplete: bool | None = None,
                      include_corrupt: bool | None = None, verify: str = "auto",
                      max_items: int | None = None) -> Iterator[dict[str, Any]]:
        """Page through ``/api/v1/history/segments`` for this device."""

        if include_incomplete is None:
            include_incomplete = self.include_incomplete
        if include_corrupt is None:
            include_corrupt = self.include_corrupt
        filters = dict(session_id=session_id, build_id=build_id,
                       include_incomplete=include_incomplete,
                       include_corrupt=include_corrupt, verify=verify)
        yield from self._iter_resource("segments", filters=filters, order="asc",
                                       max_items=max_items)

    def iter_samples(self, *, session_id: str | None = None, build_id: str | None = None,
                     var_key: str | None = None, var_keys: Iterable[str] | None = None,
                     call_site: str | None = None, source: str | None = None,
                     line: int | None = None, from_ms: int | None = None,
                     to_ms: int | None = None, from_us: int | None = None,
                     to_us: int | None = None, max_points: int | None = None,
                     include_incomplete: bool | None = None,
                     include_corrupt: bool | None = None, order: str = "asc",
                     max_items: int | None = None) -> Iterator[dict[str, Any]]:
        """Page through ``/api/v1/history/samples`` for this device.

        No ``max_points`` is applied unless the caller passes one, so the
        default archive is the complete sample view, not a downsampled plot.
        """

        if include_incomplete is None:
            include_incomplete = self.include_incomplete
        if include_corrupt is None:
            include_corrupt = self.include_corrupt
        keys = list(var_keys) if var_keys is not None else None
        filters = dict(session_id=session_id, build_id=build_id, var_key=var_key,
                       var_keys=keys, call_site=call_site, source=source, line=line,
                       from_ms=from_ms, to_ms=to_ms, from_us=from_us, to_us=to_us,
                       max_points=max_points, include_incomplete=include_incomplete,
                       include_corrupt=include_corrupt)
        yield from self._iter_resource("samples", filters=filters, order=order,
                                       max_items=max_items)

    def iter_events(self, *, session_id: str | None = None, build_id: str | None = None,
                    kind: str | None = None, kinds: Iterable[str] | None = None,
                    var_key: str | None = None, call_site: str | None = None,
                    source: str | None = None, line: int | None = None,
                    actor: str | None = None, request_id: str | None = None,
                    level: str | None = None, text: str | None = None,
                    text_contains: str | None = None, from_ms: int | None = None,
                    to_ms: int | None = None, from_us: int | None = None,
                    to_us: int | None = None, order: str = "asc",
                    max_items: int | None = None) -> Iterator[dict[str, Any]]:
        """Page through ``/api/v1/history/events`` for this device."""

        kind_list = list(kinds) if kinds is not None else None
        filters = dict(session_id=session_id, build_id=build_id, kind=kind,
                       kinds=kind_list, var_key=var_key, call_site=call_site,
                       source=source, line=line, actor=actor, request_id=request_id,
                       level=level, text=text, text_contains=text_contains,
                       from_ms=from_ms, to_ms=to_ms, from_us=from_us, to_us=to_us)
        yield from self._iter_resource("events", filters=filters, order=order,
                                       max_items=max_items)

    # -- file hashing / download ---------------------------------------------

    @staticmethod
    def _hash_file(path: Path, algorithms: Iterable[str]) -> dict[str, str]:
        hashers = {algo: hashlib.new(algo) for algo in sorted(set(algorithms))}
        with path.open("rb") as stream:
            while True:
                chunk = stream.read(256 * 1024)
                if not chunk:
                    break
                for hasher in hashers.values():
                    hasher.update(chunk)
        return {algo: hasher.hexdigest() for algo, hasher in hashers.items()}

    def _existing_info(self, target: Path, expected_size: int | None,
                       expected_hashes: Mapping[str, str],
                       manifest_sha256: str | None = None) -> dict[str, Any] | None:
        """Return local verification info only if an existing file may be skipped.

        A skip requires at least one digest anchor: server-supplied
        ``expected_hashes`` and/or the SHA-256 recorded in the archive
        manifest.  Size equality alone is never enough.  When a manifest
        digest exists the current bytes must match it even if the server also
        supplied hashes; otherwise the file is re-downloaded.
        """

        try:
            stat = target.lstat()
        except OSError:
            return None
        if not target.is_file() or target.is_symlink():
            return None
        if expected_size is not None and stat.st_size != expected_size:
            return None
        if not expected_hashes and not manifest_sha256:
            return None
        algorithms = {"sha256"} | set(expected_hashes)
        try:
            hashes = self._hash_file(target, algorithms)
        except OSError:
            return None
        for algo, wanted in expected_hashes.items():
            if hashes.get(algo) != wanted:
                return None
        if manifest_sha256 and hashes.get("sha256") != manifest_sha256:
            return None
        return dict(size=stat.st_size, sha256=hashes["sha256"], md5=hashes.get("md5", ""),
                    manifest_hash_verified=bool(manifest_sha256))

    def _download_attempt(self, filename: str, part: Path, offset: int,
                          expected_size: int | None,
                          metadata_hashes: Mapping[str, str],
                          manifest_sha256: str | None = None):
        """One HTTP attempt; returns verification info without renaming."""

        http = self._http
        path = RECORDING_PATH + filename
        try:
            response = http.open_download(filename, range_start=offset)
        except urllib.error.HTTPError as exc:
            status = int(exc.code)
            retry_after = _retry_after(exc.headers)
            detail = http.error_detail(exc)
            retryable = http.retryable_status(status)
            if status == 416 and offset > 0:
                # The local .part is no longer a valid prefix (the remote file
                # changed): drop it and let the retry start from zero.
                _safe_unlink(part)
                retryable = True
            raise HistorySyncHTTPError(status, "GET", path, detail=detail,
                                       retryable=retryable, retry_after=retry_after) from None
        except (urllib.error.URLError, http.client.HTTPException, OSError, TimeoutError) as exc:
            raise http.transport_error(exc, path, 1) from None

        with response:
            status = int(getattr(response, "status", 0) or response.getcode())
            headers = response.headers
            if status == 416:
                _safe_unlink(part)
                raise HistorySyncHTTPError(416, "GET", path, detail="Range 不可满足",
                                           retryable=offset > 0)
            if status not in (200, 206):
                raise HistorySyncHTTPError(status, "GET", path,
                                           detail="下载响应既不是 200 也不是 206")
            try:
                if status == 206:
                    match = _CONTENT_RANGE_RE.fullmatch(str(headers.get("Content-Range", "")).strip())
                    if offset <= 0 or not match:
                        _safe_unlink(part)
                        raise HistorySyncTransportError(
                            "下载响应的 Content-Range 与本地断点不匹配，已丢弃断点", retryable=True)
                    start = int(match.group(1))
                    if start != offset:
                        _safe_unlink(part)
                        raise HistorySyncTransportError(
                            "下载响应的 Content-Range 起点与本地断点不一致，已丢弃断点", retryable=True)
                    total = None if match.group(3) == "*" else int(match.group(3))
                    mode = "ab"
                    if total is not None and total < offset:
                        _safe_unlink(part)
                        raise HistorySyncTransportError(
                            "下载响应的 Content-Range 总长度小于本地断点，已丢弃断点", retryable=True)
                else:
                    # The server ignored Range (the current Edge route does):
                    # restart from zero instead of corrupting the prefix.
                    total = _int_header(headers, "Content-Length")
                    mode = "wb"
                part.parent.mkdir(parents=True, exist_ok=True)
                with part.open(mode) as stream:
                    while True:
                        chunk = response.read(self.chunk_size)
                        if not chunk:
                            break
                        stream.write(chunk)
                    stream.flush()
                    os.fsync(stream.fileno())
            except HistorySyncError:
                raise
            except (urllib.error.URLError, http.client.HTTPException, OSError, TimeoutError) as exc:
                raise http.transport_error(exc, path, 1) from None

        final_size = part.stat().st_size
        try:
            header_hashes = response_hashes(headers)
            expected = _merge_hashes(metadata_hashes, header_hashes)
        except HistorySyncError:
            _safe_unlink(part)
            raise
        except Exception as exc:  # defensive: never leak a raw traceback as a retry
            _safe_unlink(part)
            raise HistorySyncProtocolError(f"解析下载响应哈希失败：{type(exc).__name__}") from None
        if final_size == 0 and expected_size != 0:
            raise HistorySyncIncompleteError(
                f"分段 {filename} 下载响应为空（.part 已保留）", retryable=True)
        if total is not None and final_size != total:
            if final_size < total:
                raise HistorySyncIncompleteError(
                    f"分段 {filename} 下载未完成：{final_size}/{total} 字节（.part 已保留）",
                    retryable=True)
            _safe_unlink(part)
            raise HistorySyncIntegrityError(
                f"分段 {filename} 超出 Content-Length/Content-Range 声明：{final_size}/{total} 字节")
        if expected_size is not None and final_size != expected_size:
            if final_size < expected_size:
                raise HistorySyncIncompleteError(
                    f"分段 {filename} 下载未完成：{final_size}/{expected_size} 字节（.part 已保留）",
                    retryable=True)
            _safe_unlink(part)
            raise HistorySyncIntegrityError(
                f"分段 {filename} 大小超出清单：{final_size}/{expected_size} 字节")
        needed = {"sha256"} | set(expected)
        try:
            hashes = self._hash_file(part, needed)
        except OSError as exc:
            raise HistorySyncError(f"无法读取临时文件 {part.name}：{exc.strerror or exc}") from None
        for algo, wanted in expected.items():
            actual = hashes.get(algo, "")
            if actual != wanted:
                _safe_unlink(part)
                raise HistorySyncIntegrityError(
                    f"分段 {filename} 的 {algo} 校验失败：期望 {wanted}，实际 {actual or '<无>'}")
        manifest_verified = False
        if manifest_sha256:
            actual_sha = hashes["sha256"]
            if actual_sha == manifest_sha256:
                manifest_verified = True
            elif expected:
                # A server-supplied digest matched, so it is authoritative.
                # The old manifest baseline may differ after the Edge starts
                # exposing hashes or re-materialises a segment; refresh it.
                LOGGER.warning(
                    "分段 %s 已通过服务端摘要校验，但与旧 manifest 的 sha256 不同；"
                    "以服务端摘要为准并更新本地基线", filename)
            else:
                _safe_unlink(part)
                raise HistorySyncIntegrityError(
                    f"分段 {filename} 与归档 manifest 记录的 sha256 不一致：期望 "
                    f"{manifest_sha256}，实际 {actual_sha or '<无>'}（服务端未提供摘要）")
        hash_source = "server" if expected else ("manifest" if manifest_verified else "none")
        return dict(size=final_size, sha256=hashes["sha256"], md5=hashes.get("md5", ""),
                    hash_verified=bool(expected), manifest_hash_verified=manifest_verified,
                    hash_source=hash_source, hashes=expected)

    def download_segment(self, filename: str, *, session_id: str | None = None,
                         target_dir: Any = None, expected_size: int | None = None,
                         expected_hashes: Mapping[str, str] | None = None,
                         manifest_sha256: str | None = None,
                         overwrite: bool = False) -> SegmentDownload:
        """Download one ``/api/v1/recordings/{filename}`` into the archive.

        Existing files are skipped only when their size (if known) and at
        least one digest anchor match: server ``expected_hashes`` and/or the
        SHA-256 previously recorded in the archive manifest
        (``manifest_sha256``).  With neither digest an existing file is
        re-downloaded rather than trusted by size alone.  ``hash_verified`` is
        true only for a matched server digest; a matched manifest baseline is
        reported as ``manifest_hash_verified=True`` with ``hash_source`` set
        accordingly.

        A failed transfer leaves ``<name>.part``; a later call resumes it with
        ``Range`` when the server supports ``206``, otherwise restarts safely
        from zero.  The final filename only appears after verification and an
        atomic rename.
        """

        safe_name = safe_segment_filename(filename)
        if type(overwrite) is not bool:
            raise HistorySyncConfigError("overwrite 必须是布尔值")
        if expected_size is not None and (type(expected_size) is not int or expected_size < 0):
            raise HistorySyncConfigError("expected_size 必须是非负整数或 None")
        expected: dict[str, str] = {}
        if expected_hashes is not None:
            if not isinstance(expected_hashes, Mapping):
                raise HistorySyncConfigError("expected_hashes 必须是 {算法: 十六进制摘要} 映射")
            for algo, value in expected_hashes.items():
                parsed = _parse_hash_value(str(algo), value, label=f"expected_hashes.{algo}")
                if parsed is not None:
                    expected[parsed[0]] = parsed[1]
        manifest_digest: str | None = None
        if manifest_sha256 not in (None, ""):
            if not isinstance(manifest_sha256, str):
                raise HistorySyncConfigError(
                    "manifest_sha256 必须是 64 位十六进制 SHA-256 字符串或 None")
            try:
                parsed_manifest = _parse_hash_value(
                    "sha256", manifest_sha256, label="manifest_sha256")
            except HistorySyncProtocolError as exc:
                raise HistorySyncConfigError(str(exc)) from None
            if parsed_manifest is None:  # pragma: no cover - sha256 is always supported
                raise HistorySyncConfigError("manifest_sha256 必须是 SHA-256 摘要")
            manifest_digest = parsed_manifest[1]

        if target_dir is not None:
            if session_id is not None and not isinstance(session_id, str):
                raise HistorySyncConfigError("session_id 必须是字符串")
            try:
                directory = Path(target_dir).expanduser().resolve()
            except (OSError, RuntimeError) as exc:
                raise HistorySyncConfigError(f"target_dir 无效：{exc}") from None
            if directory.exists() and not directory.is_dir():
                raise HistorySyncConfigError("target_dir 已存在但不是目录")
        elif session_id is not None:
            directory = self.session_dir(session_id) / "recordings"
        else:
            raise HistorySyncConfigError("download_segment 需要 session_id 或 target_dir")
        target = _ensure_within(directory, directory / safe_name)
        part = _ensure_within(directory, directory / (safe_name + ".part"))

        if target.exists() and target.is_symlink():
            raise HistorySyncPathError("归档目标是符号链接，拒绝读写")
        if target.exists() and not target.is_file():
            raise HistorySyncPathError("归档目标已存在但不是普通文件")
        if not overwrite:
            existing = self._existing_info(target, expected_size, expected, manifest_digest)
            if existing is not None:
                source = "server" if expected else "manifest"
                LOGGER.info("跳过已存在分段 %s（%d 字节，hash_verified=%s，hash_source=%s）",
                            safe_name, existing["size"], bool(expected), source)
                return SegmentDownload(
                    filename=safe_name, path=str(target), session_id=session_id,
                    status="skipped", size=existing["size"], sha256=existing["sha256"],
                    md5=existing["md5"], hash_verified=bool(expected),
                    manifest_hash_verified=existing["manifest_hash_verified"],
                    hash_source=source, attempts=0, expected_size=expected_size)
            if target.exists():
                LOGGER.info(
                    "已存在分段 %s 未通过摘要/大小校验，或缺少可比对的摘要；将重新下载",
                    safe_name)

        try:
            directory.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise HistorySyncError(f"无法创建归档目录：{exc.strerror or exc}") from None
        # Re-check containment after mkdir in case a parent was a symlink that
        # did not exist before this call.
        target = _ensure_within(directory, target)
        part = _ensure_within(directory, part)

        attempts = 0
        last_error: HistorySyncError | None = None
        for attempt in range(1, self._http.retries + 2):
            attempts = attempt
            try:
                offset = part.stat().st_size if part.exists() else 0
                if part.is_symlink() or (part.exists() and not part.is_file()):
                    raise HistorySyncPathError("临时文件路径不是普通文件")
                if offset and expected_size is not None and offset > expected_size:
                    _safe_unlink(part)
                    offset = 0
                LOGGER.info("下载分段 %s：第 %d 次尝试，offset=%d", safe_name, attempt, offset)
                info = self._download_attempt(safe_name, part, offset, expected_size,
                                              expected, manifest_digest)
                try:
                    os.replace(part, target)
                except OSError as exc:
                    raise HistorySyncError(
                        f"无法将临时文件重命名为 {safe_name}：{exc.strerror or exc}") from None
                LOGGER.info(
                    "分段 %s 已归档（%d 字节，hash_verified=%s，hash_source=%s，尝试 %d 次）",
                    safe_name, info["size"], info["hash_verified"], info["hash_source"], attempt)
                return SegmentDownload(
                    filename=safe_name, path=str(target), session_id=session_id,
                    status="downloaded", size=info["size"], sha256=info["sha256"],
                    md5=info["md5"], hash_verified=info["hash_verified"],
                    manifest_hash_verified=info["manifest_hash_verified"],
                    hash_source=info["hash_source"], attempts=attempt,
                    expected_size=expected_size)
            except HistorySyncIntegrityError as exc:
                last_error = exc
                exc.attempts = attempt  # type: ignore[attr-defined]
                _safe_unlink(part)
                if not exc.retryable or attempt > self._http.retries:
                    raise
                LOGGER.info("分段 %s 完整性校验失败（第 %d 次尝试），准备重试：%s",
                            safe_name, attempt, exc)
                self._http.sleep_backoff(attempt)
            except (HistorySyncHTTPError, HistorySyncTransportError) as exc:
                last_error = exc
                exc.attempts = attempt
                if not exc.retryable or attempt > self._http.retries:
                    raise
                LOGGER.info("分段 %s 第 %d 次尝试失败，准备重试：%s", safe_name, attempt, exc)
                self._http.sleep_backoff(attempt, getattr(exc, "retry_after", None))
        if last_error is not None:  # pragma: no cover - loop always raises or returns
            raise last_error
        raise HistorySyncError(f"分段 {safe_name} 下载失败")  # pragma: no cover

    # -- archive helpers ------------------------------------------------------

    @staticmethod
    def _load_json(path: Path, default: Any) -> Any:
        try:
            with path.open("r", encoding="utf-8") as stream:
                return json.load(stream)
        except (OSError, ValueError):
            return default

    def _load_manifest(self, session_dir: Path) -> dict[str, Any]:
        data = self._load_json(session_dir / "manifest.json", {})
        return data if isinstance(data, dict) else {}

    def _archive_jsonl(self, path: Path, items: Iterable[Mapping[str, Any]]) -> tuple[int, str]:
        """Stream items to ``<name>.tmp``, hash, fsync and atomically replace."""

        path.parent.mkdir(parents=True, exist_ok=True)
        temp = path.with_name(path.name + ".tmp")
        digest = hashlib.sha256()
        count = 0
        try:
            with temp.open("w", encoding="utf-8", newline="\n") as stream:
                for item in items:
                    line = json.dumps(item, ensure_ascii=False, separators=(",", ":"),
                                      sort_keys=True) + "\n"
                    encoded = line.encode("utf-8")
                    stream.write(line)
                    digest.update(encoded)
                    count += 1
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temp, path)
        except HistorySyncError:
            _safe_unlink(temp)
            raise
        except OSError as exc:
            _safe_unlink(temp)
            raise HistorySyncError(f"无法写入 {path.name}：{exc.strerror or exc}") from None
        except BaseException:
            _safe_unlink(temp)
            raise
        return count, digest.hexdigest()

    @staticmethod
    def _error_entry(scope: str, exc: BaseException, *, session_id: str | None = None,
                     segment: str | None = None) -> dict[str, Any]:
        entry: dict[str, Any] = {"scope": scope, "type": type(exc).__name__,
                                 "message": str(exc)}
        if session_id is not None:
            entry["session_id"] = session_id
        if segment is not None:
            entry["segment"] = segment
        status = getattr(exc, "status", None)
        if isinstance(status, int):
            entry["status"] = status
        attempts = getattr(exc, "attempts", None)
        if isinstance(attempts, int) and attempts > 0:
            entry["attempts"] = attempts
        return entry

    @staticmethod
    def _stable_session(session: Mapping[str, Any]) -> bool:
        return (session.get("stopped_at") is not None and not session.get("active")
                and not session.get("unfinished"))

    def _may_skip_snapshot(self, previous: Mapping[str, Any], key: str, path: Path,
                           session: Mapping[str, Any], stable: bool) -> dict[str, Any] | None:
        if not stable:
            return None
        if previous.get("session_id") != session.get("session_id"):
            return None
        if previous.get("device_id") != self.device_id:
            return None
        updated = session.get("updated_at")
        if updated is None or previous.get("session_updated_at") != updated:
            return None
        info = previous.get(key)
        if not isinstance(info, dict) or info.get("complete") is not True:
            return None
        if not path.is_file():
            return None
        expected_sha = _manifest_sha256(info.get("sha256"))
        if not expected_sha:
            return None
        try:
            actual_sha = self._hash_file(path, ("sha256",))["sha256"]
        except OSError:
            return None
        if actual_sha != expected_sha:
            LOGGER.warning("快照 %s 与 manifest 记录的 sha256 不一致，将重新导出", path.name)
            return None
        return info

    def _sync_session(self, report: SyncReport, session: Mapping[str, Any], *, build_id: str | None,
                      include_events: bool, include_samples: bool, include_incomplete: bool,
                      include_corrupt: bool, refresh_snapshots: bool) -> SessionReport:
        raw_id = session.get("session_id")
        sreport = SessionReport(session_id=str(raw_id) if raw_id is not None else "",
                                directory="")
        report.sessions.append(sreport)

        def fail(scope: str, exc: BaseException, *, segment: str | None = None) -> None:
            entry = self._error_entry(scope, exc, session_id=sreport.session_id or None,
                                      segment=segment)
            # Redact again defensively in case an OSError message echoed something.
            entry["message"] = self._http.redact(entry["message"])
            sreport.errors.append(entry)
            report.errors.append(entry)

        try:
            sid = _safe_component(raw_id, "session_id")
            if not isinstance(raw_id, str):  # pragma: no cover - _safe_component handles
                raise HistorySyncPathError("session_id 必须是字符串")
            session_dir = self.session_dir(sid)
            sreport.session_id = sid
            sreport.directory = str(session_dir)
        except HistorySyncError as exc:
            fail("session", exc)
            sreport.status = "failed"
            return sreport

        previous = self._load_manifest(session_dir)
        stable = self._stable_session(session)
        try:
            session_dir.mkdir(parents=True, exist_ok=True)
            recordings_dir = _ensure_within(session_dir, session_dir / "recordings")
        except (OSError, HistorySyncError) as exc:
            fail("session", exc)
            sreport.status = "failed"
            return sreport

        # 1) Current segment listing (always fetched: it is how new segments or
        #    a completed .incomplete segment are discovered).
        try:
            segments = list(self.iter_segments(session_id=sid, build_id=build_id,
                                               include_incomplete=include_incomplete,
                                               include_corrupt=include_corrupt))
        except (HistorySyncError, OSError) as exc:
            fail("segments", exc)
            sreport.status = "failed"
            self._save_manifest(session_dir, previous, sreport, session, None, None)
            return sreport

        try:
            _atomic_write_json(session_dir / "session.json", dict(session))
            _atomic_write_json(session_dir / "segments.json", segments)
        except HistorySyncError as exc:
            fail("metadata", exc)

        old_entries: dict[str, dict[str, Any]] = {}
        for entry in previous.get("segments", []):
            if isinstance(entry, dict) and isinstance(entry.get("name"), str):
                old_entries[entry["name"]] = dict(entry)

        # 2) Segments: incremental skip by session directory + segment name.
        #    A complete segment is skipped only when its bytes match the
        #    SHA-256 recorded in the first archive manifest (and any digest
        #    supplied by the server).  No baseline/no server hash means a
        #    re-download; an unverified skip is never taken.  Live
        #    .mcap.incomplete snapshots may grow, so they are not skipped by
        #    the old manifest baseline: each opt-in run re-downloads the
        #    current prefix (a server hash, when present, may still allow a
        #    skip).
        for item in segments:
            raw_name = item.get("name")
            try:
                name = safe_segment_filename(raw_name)
                metadata_hashes = segment_hashes(item)
                declared_size = _metadata_size(item)
                is_incomplete = bool(item.get("incomplete")) or name.endswith(".incomplete")
                # A live .mcap.incomplete grows while being written; its listed
                # size is a lower bound at best, so only complete segments get
                # a strict size expectation from the listing.
                expected_size = None if is_incomplete else declared_size
                manifest_sha: str | None = None
                if not is_incomplete:
                    manifest_entry = old_entries.get(name)
                    if isinstance(manifest_entry, dict):
                        manifest_sha = _manifest_sha256(manifest_entry.get("sha256")) or None
                        if manifest_entry.get("sha256") not in (None, "") and manifest_sha is None:
                            LOGGER.warning(
                                "manifest 中分段 %s 的 sha256 缺失或无效，本次不跳过、重新下载",
                                name)
                download = self.download_segment(
                    name, session_id=sid, expected_size=expected_size,
                    expected_hashes=metadata_hashes, manifest_sha256=manifest_sha)
                result = SegmentResult(
                    session_id=sid, name=name,
                    status="skipped" if download.skipped else "downloaded",
                    path=download.path, size=download.size, sha256=download.sha256,
                    hash_verified=download.hash_verified,
                    manifest_hash_verified=download.manifest_hash_verified,
                    hash_source=download.hash_source, attempts=download.attempts)
                sreport.segments.append(result)
                old_entries[name] = dict(
                    name=name, size=download.size, sha256=download.sha256,
                    hash_verified=download.hash_verified,
                    hash_source=download.hash_source,
                    complete=bool(item.get("complete", not is_incomplete)),
                    incomplete=is_incomplete, corrupt=bool(item.get("corrupt")),
                    downloaded_at=_utc_now())
            except (HistorySyncError, OSError) as exc:
                message = self._http.redact(str(exc))
                failed = SegmentResult(
                    session_id=sid, name=str(raw_name), status="failed",
                    error=message, error_type=type(exc).__name__,
                    attempts=int(getattr(exc, "attempts", 0) or 0))
                sreport.segments.append(failed)
                entry = self._error_entry("segment", exc, session_id=sid,
                                          segment=str(raw_name))
                entry["message"] = message
                sreport.errors.append(entry)
                report.errors.append(entry)

        # 3) Events / samples snapshots.  For a finished session whose
        #    updated_at is unchanged and whose snapshot is already complete,
        #    skip the expensive re-query unless refresh_snapshots was requested.
        manifest_events = previous.get("events") if isinstance(previous.get("events"), dict) else None
        manifest_samples = previous.get("samples") if isinstance(previous.get("samples"), dict) else None

        events_path = session_dir / "events.jsonl"
        if include_events:
            skip_info = None if refresh_snapshots else self._may_skip_snapshot(
                previous, "events", events_path, session, stable)
            if skip_info is not None:
                sreport.events = dict(status="skipped", count=int(skip_info.get("count") or 0),
                                      total=int(skip_info.get("total") or skip_info.get("count") or 0),
                                      sha256=skip_info.get("sha256", ""),
                                      hash_verified=False, manifest_hash_verified=True,
                                      hash_source="manifest")
                manifest_events = dict(skip_info, hash_verified=False, hash_source="manifest")
            else:
                try:
                    count, digest = self._archive_jsonl(
                        events_path, self.iter_events(session_id=sid, build_id=build_id, order="asc"))
                    manifest_events = dict(status="archived", complete=True, count=count,
                                           total=count, sha256=digest, file="events.jsonl",
                                           hash_verified=False, hash_source="none",
                                           updated_at=_utc_now())
                    sreport.events = dict(status="archived", count=count, total=count,
                                          sha256=digest, hash_verified=False,
                                          manifest_hash_verified=False, hash_source="none")
                except (HistorySyncError, OSError) as exc:
                    sreport.events = dict(status="failed", error=self._http.redact(str(exc)))
                    fail("events", exc)
        elif manifest_events is not None and not events_path.is_file():
            manifest_events = None

        samples_path = session_dir / "samples.jsonl"
        if include_samples:
            skip_info = None if refresh_snapshots else self._may_skip_snapshot(
                previous, "samples", samples_path, session, stable)
            if skip_info is not None:
                sreport.samples = dict(status="skipped", count=int(skip_info.get("count") or 0),
                                       total=int(skip_info.get("total") or skip_info.get("count") or 0),
                                       sha256=skip_info.get("sha256", ""),
                                       hash_verified=False, manifest_hash_verified=True,
                                       hash_source="manifest")
                manifest_samples = dict(skip_info, hash_verified=False, hash_source="manifest")
            else:
                try:
                    count, digest = self._archive_jsonl(
                        samples_path, self.iter_samples(
                            session_id=sid, build_id=build_id, order="asc",
                            include_incomplete=include_incomplete,
                            include_corrupt=include_corrupt))
                    manifest_samples = dict(status="archived", complete=True, count=count,
                                            total=count, sha256=digest, file="samples.jsonl",
                                            hash_verified=False, hash_source="none",
                                            updated_at=_utc_now())
                    sreport.samples = dict(status="archived", count=count, total=count,
                                           sha256=digest, hash_verified=False,
                                           manifest_hash_verified=False, hash_source="none")
                except (HistorySyncError, OSError) as exc:
                    sreport.samples = dict(status="failed", error=self._http.redact(str(exc)))
                    fail("samples", exc)
        elif manifest_samples is not None and not samples_path.is_file():
            manifest_samples = None

        # 4) Session status and manifest.
        if not sreport.errors:
            sreport.status = "complete"
        elif (any(seg.status in ("downloaded", "skipped") for seg in sreport.segments)
              or (sreport.events or {}).get("status") in ("archived", "skipped")
              or (sreport.samples or {}).get("status") in ("archived", "skipped")
              or (session_dir / "session.json").is_file()):
            sreport.status = "partial"
        else:
            sreport.status = "failed"
        self._save_manifest(session_dir, previous, sreport, session, manifest_events,
                            manifest_samples, old_entries)
        return sreport

    def _save_manifest(self, session_dir: Path, previous: Mapping[str, Any],
                       sreport: SessionReport, session: Mapping[str, Any],
                       manifest_events: dict[str, Any] | None,
                       manifest_samples: dict[str, Any] | None,
                       entries: dict[str, dict[str, Any]] | None = None) -> None:
        if entries is None:
            entries = {}
            for item in previous.get("segments", []):
                if isinstance(item, dict) and isinstance(item.get("name"), str):
                    entries[item["name"]] = dict(item)
            for seg in sreport.segments:
                if seg.status in ("downloaded", "skipped"):
                    existing = entries.get(seg.name, {})
                    entries[seg.name] = dict(
                        existing, name=seg.name, size=seg.size, sha256=seg.sha256,
                        hash_verified=seg.hash_verified, hash_source=seg.hash_source)
        for name, entry in list(entries.items()):
            normalized = dict(entry)
            source = normalized.get("hash_source")
            if source not in ("server", "manifest", "none"):
                # Legacy manifest entries did not carry hash_source.  Never
                # claim that an unverified old download is server-attested.
                source = "server" if normalized.get("hash_verified") is True else "none"
            normalized["hash_source"] = source
            normalized.pop("manifest_hash_verified", None)
            entries[name] = normalized
        # Explicit integrity state: complete/ok only mean the run finished, so
        # the manifest also records how many segments rest on a server digest,
        # on the local manifest baseline, or on a fresh download with neither.
        total_entries = len(entries)
        server_verified = sum(1 for entry in entries.values()
                              if entry.get("hash_verified") is True)
        manifest_verified = sum(1 for entry in entries.values()
                                if entry.get("hash_verified") is not True
                                and entry.get("hash_source") == "manifest")
        unverified = total_entries - server_verified - manifest_verified
        integrity = dict(
            segments=total_entries,
            server_hash_verified=server_verified,
            manifest_hash_verified=manifest_verified,
            unverified_segments=unverified,
            all_server_hash_verified=bool(total_entries) and server_verified == total_entries,
            all_digest_verified=bool(total_entries) and unverified == 0,
        )
        manifest = dict(
            schema=1,
            device_id=self.device_id,
            session_id=sreport.session_id,
            session_updated_at=session.get("updated_at"),
            session_status=session.get("status"),
            session_stopped_at=session.get("stopped_at"),
            stable=self._stable_session(session),
            updated_at=_utc_now(),
            complete=sreport.status == "complete",
            integrity=integrity,
            segments=[entries[name] for name in sorted(entries)],
            events=manifest_events,
            samples=manifest_samples,
        )
        try:
            _atomic_write_json(session_dir / "manifest.json", manifest)
        except HistorySyncError as exc:
            sreport.errors.append(self._error_entry("manifest", exc,
                                                    session_id=sreport.session_id))
            if sreport.status == "complete":
                sreport.status = "partial"

    # -- high-level sync ------------------------------------------------------

    def sync(self, *, build_id: str | None = None, session_ids: Iterable[str] | None = None,
             from_ms: int | None = None, to_ms: int | None = None,
             include_samples: bool | None = None, include_events: bool | None = None,
             include_incomplete: bool | None = None, include_corrupt: bool | None = None,
             refresh_snapshots: bool = False, save_report: bool = True) -> SyncReport:
        """Incrementally archive this device's sessions, segments and snapshots.

        * Sessions/segments/events (and samples only when opted in) are read
          via paginated GETs.  ``samples.jsonl`` is opt-in because the samples
          view can be much larger than the raw MCAP archive:
          ``include_samples`` defaults to ``False``; pass
          ``include_samples=True`` (or ``sync(include_samples=True)``) to
          export it.  ``events.jsonl`` stays on by default.
        * An existing segment at ``<device>/sessions/<session>/recordings/
          <filename>`` is skipped only when its size matches the listing (when
          known) and its SHA-256 matches the SHA-256 recorded in the local
          manifest and any server-supplied digest.  A missing manifest digest
          or a mismatch causes a re-download; an existing file is never
          skipped on size alone.  ``hash_verified`` is true only for a matched
          server digest; a matched local baseline sets
          ``manifest_hash_verified=True``.
        * Finished sessions with an unchanged ``updated_at`` and complete
          snapshots whose local SHA-256 still matches the manifest skip
          re-querying events/samples on a later run.  A tampered snapshot is
          re-exported.
        * Per-segment and per-snapshot failures are recorded in the returned
          report and do not abort remaining work; an unreachable server or a
          failed sessions listing raises.  Check :attr:`SyncReport.ok`.
        * ``ok`` only means the pull/archive run completed without errors; it
          is not a server attestation.  Check :attr:`SyncReport.integrity` and
          the per-segment ``hash_verified`` / ``manifest_hash_verified`` /
          ``hash_source`` values before treating archived bytes as
          server-verified.  Never delete Edge/board originals on the strength
          of ``ok`` or ``manifest.complete`` alone.
        * ``sync-report.json`` is atomically replaced when ``save_report`` is
          true.  It never contains the token or request headers.
        """

        if type(refresh_snapshots) is not bool or type(save_report) is not bool:
            raise HistorySyncConfigError("refresh_snapshots/save_report 必须是布尔值")
        use_events = self.include_events if include_events is None else include_events
        use_samples = self.include_samples if include_samples is None else include_samples
        use_incomplete = self.include_incomplete if include_incomplete is None else include_incomplete
        use_corrupt = self.include_corrupt if include_corrupt is None else include_corrupt
        for label, value in (("include_events", use_events), ("include_samples", use_samples),
                             ("include_incomplete", use_incomplete), ("include_corrupt", use_corrupt)):
            if type(value) is not bool:
                raise HistorySyncConfigError(f"{label} 必须是布尔值")
        wanted: set[str] | None = None
        if session_ids is not None:
            wanted = set()
            for value in session_ids:
                if not isinstance(value, str) or not value:
                    raise HistorySyncConfigError("session_ids 只能包含非空字符串")
                wanted.add(value)

        report = SyncReport(device_id=self.device_id, base_url=self.base_url,
                            destination=str(self.destination), started_at=_utc_now())
        # A failed sessions listing (auth/TLS/unreachable/404) raises: there is
        # nothing sensible to archive and a partial report would hide it.
        for session in self.iter_sessions(build_id=build_id, from_ms=from_ms, to_ms=to_ms,
                                          order="asc"):
            if wanted is not None and session.get("session_id") not in wanted:
                continue
            self._sync_session(
                report, session, build_id=build_id, include_events=use_events,
                include_samples=use_samples, include_incomplete=use_incomplete,
                include_corrupt=use_corrupt, refresh_snapshots=refresh_snapshots)
        report.finished_at = _utc_now()
        if save_report:
            try:
                self.destination.mkdir(parents=True, exist_ok=True)
                _atomic_write_json(self.destination / "sync-report.json", report.to_dict())
            except (OSError, HistorySyncError) as exc:
                raise HistorySyncError(f"无法写入同步报告：{exc}") from None
        return report


# ---------------------------------------------------------------------------
# Device-id discovery
# ---------------------------------------------------------------------------


def resolve_device_id(base_url: str, *, ca_file: Any = None, token: str | None = "",
                      name: str | None = None, timeout: float = DEFAULT_TIMEOUT,
                      retries: int = DEFAULT_RETRIES, backoff: float = DEFAULT_BACKOFF,
                      allow_insecure_http: bool = False) -> str:
    """Return the ``device_id`` to pass to :class:`HistorySync`.

    Edge ``/api/v1/workspace`` returns its own recorder-facing device id
    (for a real Edge deployment this is ``serial-<...>``).  The Host workspace
    key ``edge-<...>`` is a Host-local alias and must **not** be sent to an
    Edge directly.  Conversely the Host console maps an ``edge-...`` key to the
    Edge id for ``/history/*`` forwarding, but it does not proxy
    ``/recordings/{filename}``; so for archiving an Edge, connect to the Edge
    and use the id returned here (or the explicit ``device_id`` from its
    workspace snapshot).

    When the workspace has exactly one device it is returned.  With several
    devices pass ``name`` (the displayed device name/alias) or specify
    ``device_id`` directly to :class:`HistorySync`.
    """

    if name is not None and not isinstance(name, str):
        raise HistorySyncConfigError("name 必须是字符串或 None")
    http = _Http(base_url, ca_file=ca_file, token=token, timeout=timeout, retries=retries,
                 backoff=backoff, allow_insecure_http=allow_insecure_http)
    snapshot = http.request_json(WORKSPACE_PATH)
    devices = snapshot.get("devices")
    if not isinstance(devices, list):
        raise HistorySyncProtocolError("GET /api/v1/workspace 响应缺少 devices 列表")
    candidates: list[dict[str, Any]] = []
    for device in devices:
        if not isinstance(device, dict):
            continue
        device_id = device.get("device_id")
        if not isinstance(device_id, str) or not device_id:
            continue
        if name is not None and device.get("name") != name and device.get("alias") != name:
            continue
        candidates.append(device)
    if len(candidates) != 1:
        ids = ", ".join(str(item.get("device_id")) for item in candidates[:8]) or "无"
        if name is not None:
            raise HistorySyncConfigError(
                f"按名称 {name!r} 匹配到 {len(candidates)} 台设备（{ids}）；请直接指定 device_id")
        raise HistorySyncConfigError(
            f"workspace 中有 {len(candidates)} 台设备（{ids}），无法唯一确定 device_id；"
            "请按 name 选择或直接指定 device_id")
    return _safe_component(candidates[0]["device_id"], "device_id")


__all__ = [
    "HistorySync", "SegmentDownload", "SegmentResult", "SessionReport", "SyncReport",
    "HistorySyncError", "HistorySyncConfigError", "HistorySyncPathError",
    "HistorySyncProtocolError", "HistorySyncHTTPError", "HistorySyncTransportError",
    "HistorySyncIncompleteError", "HistorySyncIntegrityError",
    "safe_segment_filename", "segment_hashes", "response_hashes",
    "resolve_device_id", "CLIENT_NAME", "HISTORY_PATHS", "RECORDING_PATH",
    "DEFAULT_PAGE_SIZES", "PAGE_LIMITS", "RETRYABLE_STATUSES",
]
