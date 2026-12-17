#!/usr/bin/env python3
"""PC-side history archive CLI built on top of ``history_sync.HistorySync``.

One command archives Edge recording history onto the PC *without* starting the
gateway app, front end, Codex or MCP.  The remote side is strictly read-only:
only ``GET /api/v1/workspace`` (for device-id resolution), ``GET
/api/v1/history/*`` and ``GET /api/v1/recordings/{filename}`` are issued.  No
recording is started/stopped/rewritten, no device command is sent, and this CLI
never deletes any local archive file.

Key behaviour
-------------
* Default archive = session metadata + MCAP segments (recordings) + events.
  ``samples.jsonl`` is opt-in via ``--samples`` because the derived sample view
  can be much larger than the raw MCAP archive.  ``--no-events`` skips the event
  snapshot.  ``--sessions`` / ``--recordings`` are accepted for explicitness but
  are always archived: the current ``HistorySync.sync()`` API couples session
  metadata and segment downloads, so there is deliberately no fake off-switch.
* ``--dry-run`` performs read-only planning: it lists segments that *would be
  downloaded* vs *skipped*, and whether each snapshot would be archived or
  skipped, without creating directories, downloading MCAP, writing a report or
  touching manifests.
* ``--verify`` is a local archive audit.  Before syncing it re-hashes existing
  archived files against their manifest and, on any mismatch, aborts without
  touching anything (exit 3; no delete, no repair).  After syncing it re-checks
  the files this run produced against the fresh report.
* A single JSON summary is always written to stdout (also on failures).  Human
  progress/warnings/errors go to stderr.  The token is never printed, logged,
  or embedded in the summary; error text is redacted defensively.
* Exit codes: 0 success; 1 runtime/transport/archive failure; 2 arguments or
  configuration; 3 incomplete report or failed local verification; 130
  interrupted.

The Edge must be targeted directly for a complete archive: the Host console
proxies ``/history/*`` but serves ``/recordings/{filename}`` only from its own
local recorder directory and does not proxy remote Edge recordings.  See
``docs/PC同步CLI.md`` for the full contract and limitations.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
from pathlib import Path
import re
import sys
import time
from datetime import datetime, timezone
from typing import Any, Iterable, Mapping

ROOT = Path(__file__).resolve().parents[1]
GATEWAY = ROOT / "gateway"
if str(GATEWAY) not in sys.path:
    sys.path.insert(0, str(GATEWAY))

from smartcar_debug import __version__ as PACKAGE_VERSION  # noqa: E402
from smartcar_debug.history_sync import (  # noqa: E402
    HistorySync,
    HistorySyncConfigError,
    HistorySyncError,
    HistorySyncPathError,
    resolve_device_id,
    safe_segment_filename,
    segment_hashes,
)

SCHEMA = 1
TOOL = "sync_history_to_pc"
EXIT_OK = 0
EXIT_ERROR = 1
EXIT_USAGE = 2
EXIT_INCOMPLETE = 3
EXIT_INTERRUPTED = 130

#: Keep summary JSON bounded even if an archive has thousands of bad files.
MAX_ISSUES = 50

#: Redact credential-looking ``Bearer`` values.  Restricted to token-ish ASCII
#: so ordinary prose such as "Bearer 方式" or "Bearer token；..." is not eaten.
_BEARER_TEXT_RE = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{4,}")
_HASH_LENGTHS = {"sha256": 64, "md5": 32}

HOST_EDGE_NOTE = (
    "完整归档必须直连 Edge：当前 Host 只代理 /api/v1/history/*，"
    "/api/v1/recordings/{filename} 只读取 Host 本机录制目录、不代理远端 Edge 录制文件。"
    "Host 仅适用于归档 Host 本机录制的历史；归档远端 Edge 请把 --edge 指向 Edge 地址。"
)
PLAN_NOTES = [
    "dry-run 只读：不创建目录、不下载 MCAP、不写 sync-report.json / manifest.json，也不发起 /history/events 或 /history/samples 请求。",
    "would_skip 以本地 manifest 的 SHA-256 和/或服务端摘要为基准；缺少摘要基准的既有文件会重新下载，不会仅按大小跳过。",
    "实际结果以真实运行为准：规划期间数据可能变化，重新下载若与旧 manifest 摘要不一致会使该分段失败。",
]
VERIFY_NOTE = (
    "校验只针对本地归档：重算本地 SHA-256 并对照 manifest / 本次同步报告；不联网比对服务端，"
    "不修复、不删除任何文件。当前 Edge 不返回分段摘要时，首次下载的 hash_verified=false；"
    "manifest 基线只是本地记录，不是服务端证明。"
)


# ---------------------------------------------------------------------------
# Errors / output helpers
# ---------------------------------------------------------------------------


class _UsageError(Exception):
    """Raised by the custom ArgumentParser instead of directly exiting."""


class _CliError(Exception):
    """A CLI-level failure with an explicit phase, kind and exit code."""

    def __init__(self, phase: str, message: str, *, kind: str = "error",
                 exit_code: int = EXIT_ERROR):
        super().__init__(message)
        self.phase = phase
        self.message = message
        self.kind = kind
        self.exit_code = exit_code


class _CliArgumentParser(argparse.ArgumentParser):
    """ArgumentParser that lets ``main()`` emit a JSON summary on usage errors."""

    def error(self, message: str):  # type: ignore[override]
        raise _UsageError(message)


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _configure_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError, OSError):
            pass


def _eprint(message: str) -> None:
    try:
        sys.stderr.write(message + "\n")
        sys.stderr.flush()
    except (OSError, ValueError):
        pass


def _redact_text(text: Any, token: str) -> str:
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
        return _redact_text(value, token)
    if isinstance(value, list):
        return [_redact_value(item, token) for item in value]
    if isinstance(value, dict):
        return {(key if not isinstance(key, str) else _redact_text(key, token)):
                _redact_value(item, token) for key, item in value.items()}
    return value


def _print_summary(summary: Mapping[str, Any], token: str) -> None:
    """Print the redacted summary JSON to stdout (the only stdout output)."""

    try:
        payload: Any = _redact_value(dict(summary), token)
        text = json.dumps(payload, ensure_ascii=False, indent=2, default=str)
        # Final backstop for generic Bearer values from untrusted servers.
        # Do NOT blanket-replace the raw token in serialized JSON: a very
        # short token such as "true"/"ok" would corrupt JSON syntax/keys.
        # Known tokens are already removed from every string value above.
        text = _BEARER_TEXT_RE.sub("Bearer ***", text)
    except (TypeError, ValueError, RecursionError):
        # Extremely defensive fallback: still emit valid summary JSON.
        fallback = {
            "schema": SCHEMA,
            "tool": TOOL,
            "ok": False,
            "exit_code": EXIT_ERROR,
            "error": {"type": "summary_serialization_failed", "phase": "summary",
                      "message": "无法序列化摘要 JSON；详见 stderr/原始终止码"},
        }
        text = json.dumps(fallback, ensure_ascii=False, indent=2)
    try:
        sys.stdout.write(text + "\n")
        sys.stdout.flush()
    except (OSError, ValueError):
        pass


class _RedactingStderrHandler(logging.Handler):
    """Write HistorySync progress to the *current* stderr with token redaction.

    Looking up ``sys.stderr`` at emit time keeps the handler compatible with
    redirected/test streams; it also avoids attaching token-bearing data to
    any log file.  No log file is written by this CLI.
    """

    def __init__(self, token: str):
        super().__init__()
        self._token = token
        self.setFormatter(logging.Formatter("[sync] %(message)s"))

    def emit(self, record: logging.LogRecord) -> None:
        try:
            text = _redact_text(self.format(record), self._token)
            sys.stderr.write(text + "\n")
            sys.stderr.flush()
        except (OSError, ValueError):
            pass
        except Exception:  # pragma: no cover - logging must never crash the CLI
            self.handleError(record)


def _install_progress_handler(token: str, *, quiet: bool):
    logger = logging.getLogger("smartcar_debug.history_sync")
    handler = _RedactingStderrHandler(token)
    handler.setLevel(logging.WARNING if quiet else logging.INFO)
    old_level = logger.level
    old_propagate = logger.propagate
    logger.addHandler(handler)
    logger.setLevel(logging.DEBUG)
    logger.propagate = False
    return (logger, handler, old_level, old_propagate)


def _remove_progress_handler(state) -> None:
    if state is None:
        return
    logger, handler, old_level, old_propagate = state
    logger.removeHandler(handler)
    logger.setLevel(old_level)
    logger.propagate = old_propagate


# ---------------------------------------------------------------------------
# Argument parsing
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = _CliArgumentParser(
        prog="sync_history_to_pc.py",
        description=(
            "SmartCarDebug PC 历史归档 CLI：直连 Edge 只读拉取历史到 PC（不接 app / 前端 / MCP；"
            "不启动/停止录制；不删除任何归档文件）。"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "示例（仓库根目录；token 内容不会出现在任何输出中）：\n"
            "  python tools/sync_history_to_pc.py --edge https://192.168.10.152:8765 \\\n"
            "      --ca _local/pki/ca.crt --token-file _local/pki/pc-host.token \\\n"
            "      --dest D:\\SmartCarArchive --dry-run\n"
            "  python tools/sync_history_to_pc.py --edge https://192.168.10.152:8765 \\\n"
            "      --ca _local/pki/ca.crt --token-file _local/pki/pc-host.token \\\n"
            "      --dest D:\\SmartCarArchive\n"
            "  python tools/sync_history_to_pc.py --edge https://192.168.10.152:8765 \\\n"
            "      --ca _local/pki/ca.crt --token-file _local/pki/pc-host.token \\\n"
            "      --dest D:\\SmartCarArchive --samples --verify\n"
            "\n"
            "默认归档 sessions 元数据 + MCAP(recordings) + events；samples 默认关闭（--samples 开启）；\n"
            "--sessions / --recordings 始终归档，仅作显式声明（当前 HistorySync.sync 无法关闭它们）；\n"
            "事件很多时可用 --no-events 跳过 events.jsonl；--verify 只报告不一致、不删除/不修复。\n"
            "\n"
            "Edge 直连必要：Host 只代理 /api/v1/history/*，/api/v1/recordings/{filename} 只读 Host\n"
            "本机录制目录、不代理远端 Edge；归档远端 Edge 时 --edge 必须是 Edge 地址，device_id 必须是\n"
            "Edge /api/v1/workspace 返回的 id（通常 serial-... 或 <edge_id>-mcu），不是 Host 的 edge-... 别名。\n"
            "\n"
            "stdout 只输出一份 UTF-8 JSON 摘要（成功/失败/参数错误都会输出）；stderr 输出进度、警告与错误。\n"
            "退出码：0=成功；1=运行/网络/归档异常；2=参数或配置错误；3=报告不完整或本地校验不一致；130=中断。"
        ),
    )
    parser.add_argument(
        "--edge", required=True, metavar="URL",
        help="Edge 直连根地址，如 https://192.168.10.152:8765（不要带 /api/v1；归档远端 Edge 时不要填 Host 地址）",
    )
    parser.add_argument(
        "--ca", default=None, metavar="PEM",
        help="信任 Edge 服务器证书的私有 CA（PEM 文件）；不传则用系统信任库；TLS 校验永不关闭",
    )
    parser.add_argument(
        "--token-file", default=None, metavar="FILE",
        help="Edge 配对 token 文件（只读取内容作为 Bearer 头发送；不打印、不写入摘要/报告/manifest）",
    )
    parser.add_argument(
        "--device-id", default=None, metavar="ID",
        help="Edge 侧 device_id；不传则用 resolve_device_id() 读 Edge /api/v1/workspace 解析。不是 Host 的 edge-... 别名",
    )
    parser.add_argument(
        "--device-name", default=None, metavar="NAME",
        help="可选：仅解析 device_id 时使用，workspace 有多台设备时按显示名/别名选择",
    )
    parser.add_argument(
        "--dest", required=True, metavar="DIR",
        help="PC 归档根目录：写入 <dest>/<device_id>/sessions/... 及 <dest>/sync-report.json；不会自动创建于 dry-run",
    )
    parser.add_argument(
        "--sessions", action="store_true", default=True,
        help="始终归档会话元数据（session.json / segments.json / manifest.json）；保留参数用于显式声明，当前不可关闭",
    )
    parser.add_argument(
        "--recordings", action="store_true", default=True,
        help="始终归档 MCAP 分段（recordings/*.mcap）；保留参数用于显式声明，当前不可关闭",
    )
    parser.add_argument(
        "--events", action=argparse.BooleanOptionalAction, default=True,
        help="归档 events.jsonl 快照（默认开）；事件很多时用 --no-events 关闭",
    )
    parser.add_argument(
        "--samples", action=argparse.BooleanOptionalAction, default=False,
        help="额外归档 samples.jsonl 快照（默认关；可能很大/较慢，显式用 --samples 开启）",
    )
    parser.add_argument(
        "--verify", action="store_true", default=False,
        help="本地归档复核：同步前核对已有 manifest/SHA-256，不一致则中止（只报告、不删除/修复）；同步后再核本次产物",
    )
    parser.add_argument(
        "--dry-run", action="store_true", default=False,
        help="只读规划：列出将下载/跳过的分段、将归档/跳过的快照；不建目录、不下载、不写 report/manifest",
    )
    parser.add_argument(
        "--quiet", action="store_true", default=False,
        help="不显示 stderr 进度日志（警告/错误仍输出；stdout 摘要 JSON 不受影响）",
    )
    parser.add_argument(
        "--version", action="version",
        version=f"sync_history_to_pc (smartcar-debug {PACKAGE_VERSION})",
    )
    return parser


def _validate_args(args: argparse.Namespace) -> None:
    """Semantic argument validation (before any token/network/FS access)."""

    def bad(message: str):
        raise _CliError("arguments", message, kind="arguments", exit_code=EXIT_USAGE)

    if not isinstance(args.edge, str) or not args.edge.strip():
        bad("--edge 不能为空")
    if not isinstance(args.dest, str) or not args.dest.strip():
        bad("--dest 不能为空")
    if args.ca is not None and (not isinstance(args.ca, str) or not args.ca.strip()):
        bad("--ca 不能为空字符串（不传 --ca 表示使用系统信任库）")
    if args.token_file is not None and (not isinstance(args.token_file, str) or not args.token_file.strip()):
        bad("--token-file 不能为空字符串")
    if args.device_id is not None:
        if not isinstance(args.device_id, str) or not args.device_id.strip():
            bad("--device-id 不能为空字符串")
        if args.device_name is not None:
            bad("不能同时指定 --device-id 与 --device-name：--device-name 只用于解析 device_id")
    if args.device_name is not None and (not isinstance(args.device_name, str) or not args.device_name.strip()):
        bad("--device-name 不能为空字符串")


# ---------------------------------------------------------------------------
# Token input
# ---------------------------------------------------------------------------


def load_token_file(path: str | None) -> tuple[str, dict[str, Any]]:
    """Read a token file; never echo or return the content in metadata."""

    if path is None:
        return "", {"mode": "none", "token_present": False, "token_file": None}
    token_path = Path(path).expanduser()
    try:
        is_file = token_path.is_file()
    except OSError:
        is_file = False
    if not is_file:
        raise _CliError("arguments", f"token 文件不存在或不是普通文件：{token_path}",
                        kind="arguments", exit_code=EXIT_USAGE)
    try:
        raw = token_path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError) as exc:
        raise _CliError("arguments", f"无法读取 token 文件 {token_path}：{type(exc).__name__}",
                        kind="arguments", exit_code=EXIT_USAGE) from None
    token = raw.strip()
    if not token:
        raise _CliError("arguments", f"token 文件为空：{token_path}",
                        kind="arguments", exit_code=EXIT_USAGE)
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in token):
        raise _CliError(
            "arguments",
            f"token 文件包含多行或控制字符，拒绝使用（内容不显示）：{token_path}",
            kind="arguments", exit_code=EXIT_USAGE,
        )
    if len(token) > 4096:
        raise _CliError("arguments", f"token 过长（超过 4096 字符）：{token_path}",
                        kind="arguments", exit_code=EXIT_USAGE)
    return token, {"mode": "token-file", "token_present": True, "token_file": str(token_path)}


# ---------------------------------------------------------------------------
# Hashing / manifest helpers (read-only)
# ---------------------------------------------------------------------------


def _hash_file(path: Path, algorithms: Iterable[str]) -> dict[str, str]:
    hashers = {algo: hashlib.new(algo) for algo in sorted(set(algorithms))}
    with Path(path).open("rb") as stream:
        while True:
            chunk = stream.read(256 * 1024)
            if not chunk:
                break
            for hasher in hashers.values():
                hasher.update(chunk)
    return {algo: hasher.hexdigest() for algo, hasher in hashers.items()}


def _hash_jsonl(path: Path) -> tuple[str, int]:
    """Return (sha256, line count) of a JSONL snapshot, streaming."""

    hasher = hashlib.sha256()
    lines = 0
    last = b""
    with Path(path).open("rb") as stream:
        while True:
            chunk = stream.read(256 * 1024)
            if not chunk:
                break
            hasher.update(chunk)
            lines += chunk.count(b"\n")
            last = chunk[-1:]
    if last and last != b"\n":
        lines += 1
    return hasher.hexdigest(), lines


def _metadata_size(item: Mapping[str, Any]) -> int | None:
    for key in ("size_bytes", "size"):
        value = item.get(key)
        if type(value) is int and value >= 0:
            return value
    return None


def _normalize_sha256(value: Any) -> str:
    """Mirror history_sync._manifest_sha256: valid 64-hex SHA-256 or ''."""

    if not isinstance(value, str):
        return ""
    text = value.strip().lower()
    if len(text) != 64 or any(ch not in "0123456789abcdef" for ch in text):
        return ""
    return text


def _stable_session(session: Mapping[str, Any]) -> bool:
    return (session.get("stopped_at") is not None and not session.get("active")
            and not session.get("unfinished"))


def _read_manifest(session_dir: Path) -> dict[str, Any]:
    """Read manifest.json read-only; missing/invalid manifests look empty."""

    try:
        with (Path(session_dir) / "manifest.json").open("r", encoding="utf-8") as stream:
            data = json.load(stream)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _previous_segment_entries(previous: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    entries: dict[str, dict[str, Any]] = {}
    raw = previous.get("segments")
    if isinstance(raw, list):
        for item in raw:
            if isinstance(item, Mapping) and isinstance(item.get("name"), str):
                entries[item["name"]] = dict(item)
    return entries


def _safe_entry_path(directory: Path, name: Any) -> Path | None:
    """Resolve a plain manifest file name inside *directory*, else None."""

    if not isinstance(name, str) or not name or name in {".", ".."}:
        return None
    if "/" in name or "\\" in name or "\x00" in name:
        return None
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in name):
        return None
    candidate = Path(directory) / name
    try:
        candidate.resolve().relative_to(Path(directory).resolve())
    except (OSError, ValueError):
        return None
    return candidate


# ---------------------------------------------------------------------------
# Dry-run planning (read-only; mirrors current HistorySync skip rules)
# ---------------------------------------------------------------------------


def _plan_error(scope: str, exc: BaseException, *, session_id: str | None = None,
                segment: str | None = None) -> dict[str, Any]:
    entry: dict[str, Any] = {"scope": scope, "type": type(exc).__name__, "message": str(exc)}
    if session_id is not None:
        entry["session_id"] = session_id
    if segment is not None:
        entry["segment"] = segment
    return entry


def _plan_segment(session_dir: Path, item: Mapping[str, Any],
                  previous_entries: Mapping[str, Mapping[str, Any]]) -> dict[str, Any]:
    """Classify one listed segment as ``download`` / ``skip`` / ``failed``.

    This mirrors the current ``HistorySync`` skip rules (read-only): an
    existing file is skipped only when its size (for complete segments) and
    its SHA-256 match the manifest baseline and/or server digests.  A missing
    digest baseline means a re-download, never a size-only skip.
    """

    raw_name = item.get("name") if isinstance(item, Mapping) else None
    try:
        name = safe_segment_filename(raw_name)
        metadata_hashes = segment_hashes(item)
    except HistorySyncError as exc:
        return {
            "name": str(raw_name) if raw_name is not None else "",
            "path": "",
            "action": "failed",
            "size_bytes": None,
            "local_size": None,
            "reason": f"分段条目无效：{exc}",
            "error": {"type": type(exc).__name__, "message": str(exc)},
        }

    declared_size = _metadata_size(item)
    is_incomplete = bool(item.get("incomplete")) or name.endswith(".incomplete")
    expected_size = None if is_incomplete else declared_size
    target = Path(session_dir) / "recordings" / name
    previous_entry = previous_entries.get(name) if isinstance(previous_entries, Mapping) else None
    manifest_sha = ""
    if not is_incomplete and isinstance(previous_entry, Mapping):
        manifest_sha = _normalize_sha256(previous_entry.get("sha256"))

    result: dict[str, Any] = {
        "name": name,
        "path": str(target),
        "action": "download",
        "size_bytes": declared_size,
        "local_size": None,
        "hash_source": None,
        "reason": "",
    }

    try:
        stat = target.lstat()
    except OSError:
        result["reason"] = "本地不存在"
        return result
    is_file = target.is_file()
    is_symlink = target.is_symlink()
    if is_file and not is_symlink:
        result["local_size"] = stat.st_size
    if is_symlink or not is_file:
        result["reason"] = "本地目标不是普通文件（符号链接/目录），真实运行会拒绝/重下"
        return result
    if expected_size is not None and stat.st_size != expected_size:
        result["reason"] = f"本地大小 {stat.st_size} 与清单 {expected_size} 不一致"
        return result
    if not metadata_hashes and not manifest_sha:
        result["reason"] = (
            "缺少可用摘要基准（manifest 与服务端均无有效 SHA-256）；"
            "真实运行会重新下载，不会仅按大小跳过"
        )
        return result

    algorithms = {"sha256"} | set(metadata_hashes)
    try:
        local_hashes = _hash_file(target, algorithms)
    except OSError:
        result["reason"] = "本地文件不可读，无法核对摘要；真实运行会重新下载"
        return result

    problems: list[str] = []
    for algo, wanted in sorted(metadata_hashes.items()):
        if local_hashes.get(algo) != wanted:
            problems.append(f"本地 {algo} 与服务端摘要不一致")
    if manifest_sha and local_hashes.get("sha256") != manifest_sha:
        problems.append("本地 SHA-256 与 manifest 记录不一致")
    if problems:
        result["reason"] = "；".join(problems) + (
            "；真实运行会重新下载（若远端内容仍与旧 manifest 不一致，该分段会失败；不会自动删除/修复旧文件）"
        )
        return result

    result["action"] = "skip"
    result["hash_source"] = "server" if metadata_hashes else "manifest"
    anchors = []
    if metadata_hashes:
        anchors.append("服务端摘要")
    if manifest_sha:
        anchors.append("manifest SHA-256")
    result["reason"] = "本地大小与摘要均通过（" + " + ".join(anchors) + "）"
    return result


def _plan_snapshot(key: str, path: Path, session: Mapping[str, Any],
                   previous: Mapping[str, Any], device_id: str, *, enabled: bool) -> dict[str, Any]:
    """Classify an events/samples snapshot as archive/skip/disabled (read-only)."""

    if not enabled:
        reason = "--no-events（事件快照关闭）" if key == "events" else "未启用 --samples（samples.jsonl 默认关闭）"
        return {"action": "disabled", "path": str(path), "reason": reason}

    def archive(reason: str) -> dict[str, Any]:
        return {"action": "archive", "path": str(path), "reason": reason}

    if not _stable_session(session):
        return archive("会话未稳定（未停止 / active / unfinished），不跳过快照")
    if previous.get("session_id") != session.get("session_id"):
        return archive("manifest 无匹配 session_id")
    if previous.get("device_id") != device_id:
        return archive("manifest 无匹配 device_id")
    updated = session.get("updated_at")
    if updated is None or previous.get("session_updated_at") != updated:
        return archive("会话 updated_at 缺失或已变化")
    info = previous.get(key)
    if not isinstance(info, dict) or info.get("complete") is not True:
        return archive("manifest 无完整快照记录")
    try:
        is_file = path.is_file()
    except OSError:
        is_file = False
    if not is_file:
        return archive("本地快照文件不存在")
    expected_sha = _normalize_sha256(info.get("sha256"))
    if not expected_sha:
        return archive("manifest 快照缺少有效 SHA-256，无法安全跳过")
    try:
        actual_sha = _hash_file(path, ("sha256",))["sha256"]
    except OSError:
        return archive("本地快照文件不可读")
    if actual_sha != expected_sha:
        return archive("本地快照 SHA-256 与 manifest 不一致，将重新导出")
    return {
        "action": "skip",
        "path": str(path),
        "hash_source": "manifest",
        "reason": "稳定会话 + updated_at 未变 + 本地 SHA-256 与 manifest 一致",
    }


def plan_dry_run(history, *, include_events: bool, include_samples: bool) -> dict[str, Any]:
    """Build the read-only dry-run plan.

    Only ``iter_sessions`` / ``iter_segments`` GETs and local reads/hashes are
    performed.  No directory, report, manifest, ``.part`` or MCAP is created.
    """

    device_id = str(getattr(history, "device_id", ""))
    sessions: list[dict[str, Any]] = []
    would_download: list[dict[str, Any]] = []
    would_skip: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    counts = {
        "sessions": {"total": 0, "planned": 0, "failed": 0},
        "segments": {"total": 0, "would_download": 0, "would_skip": 0,
                     "invalid": 0, "bytes_to_download": 0},
        "events": {"would_archive": 0, "would_skip": 0},
        "samples": {"would_archive": 0, "would_skip": 0},
    }

    for session in history.iter_sessions(order="asc"):
        if not isinstance(session, Mapping):
            continue
        raw_id = session.get("session_id")
        sid_text = str(raw_id) if raw_id is not None else ""
        entry: dict[str, Any] = {
            "session_id": sid_text,
            "session_status": session.get("status"),
            "stable": _stable_session(session),
            "action": "archive",
            "directory": "",
            "segments": [],
            "events": None,
            "samples": None,
        }
        counts["sessions"]["total"] += 1

        try:
            session_dir = Path(history.session_dir(raw_id))
        except (HistorySyncError, OSError) as exc:
            entry["action"] = "failed"
            err = _plan_error("session", exc, session_id=sid_text or None)
            entry["error"] = err
            errors.append(err)
            counts["sessions"]["failed"] += 1
            sessions.append(entry)
            continue
        entry["directory"] = str(session_dir)

        previous = _read_manifest(session_dir)
        previous_entries = _previous_segment_entries(previous)
        try:
            listing = list(history.iter_segments(
                session_id=str(raw_id), include_incomplete=False, include_corrupt=True))
        except (HistorySyncError, OSError) as exc:
            entry["action"] = "failed"
            err = _plan_error("segments", exc, session_id=sid_text)
            entry["error"] = err
            errors.append(err)
            counts["sessions"]["failed"] += 1
            sessions.append(entry)
            continue

        for item in listing:
            counts["segments"]["total"] += 1
            planned = _plan_segment(session_dir, item, previous_entries)
            entry["segments"].append(planned)
            action = planned.get("action")
            if action == "download":
                counts["segments"]["would_download"] += 1
                counts["segments"]["bytes_to_download"] += int(planned.get("size_bytes") or 0)
                would_download.append({
                    "session_id": sid_text,
                    "name": planned["name"],
                    "path": planned.get("path", ""),
                    "size_bytes": planned.get("size_bytes"),
                    "reason": planned.get("reason", ""),
                })
            elif action == "skip":
                counts["segments"]["would_skip"] += 1
                would_skip.append({
                    "session_id": sid_text,
                    "name": planned["name"],
                    "path": planned.get("path", ""),
                    "size_bytes": planned.get("size_bytes"),
                    "hash_source": planned.get("hash_source"),
                    "reason": planned.get("reason", ""),
                })
            else:
                counts["segments"]["invalid"] += 1
                err = {
                    "scope": "segment",
                    "type": (planned.get("error") or {}).get("type", "HistorySyncError"),
                    "message": (planned.get("error") or {}).get("message", planned.get("reason", "")),
                    "session_id": sid_text,
                    "segment": str(planned.get("name", "")),
                }
                errors.append(err)

        events_plan = _plan_snapshot(
            "events", session_dir / "events.jsonl", session, previous, device_id,
            enabled=bool(include_events))
        samples_plan = _plan_snapshot(
            "samples", session_dir / "samples.jsonl", session, previous, device_id,
            enabled=bool(include_samples))
        entry["events"] = events_plan
        entry["samples"] = samples_plan
        for prefix, snap in (("events", events_plan), ("samples", samples_plan)):
            if snap["action"] == "archive":
                counts[prefix]["would_archive"] += 1
            elif snap["action"] == "skip":
                counts[prefix]["would_skip"] += 1
        counts["sessions"]["planned"] += 1
        sessions.append(entry)

    plan: dict[str, Any] = {
        "ok": not errors,
        "sessions": sessions,
        "would_download": would_download,
        "would_skip": would_skip,
        "counts": counts,
        "errors": errors,
        "notes": list(PLAN_NOTES),
    }
    return plan


# ---------------------------------------------------------------------------
# Local archive verification (read-only; no deletes, no repairs)
# ---------------------------------------------------------------------------


class _Issues:
    def __init__(self, limit: int = MAX_ISSUES):
        self.limit = max(1, int(limit))
        self.total = 0
        self.items: list[dict[str, Any]] = []

    def add(self, **issue: Any) -> None:
        self.total += 1
        if len(self.items) < self.limit:
            self.items.append({key: value for key, value in issue.items() if value is not None})


def _verify_result(issues: _Issues, *, scope: str, manifests: int | None = None,
                   segments_checked: int = 0, snapshots_checked: int = 0) -> dict[str, Any]:
    result: dict[str, Any] = {
        "ok": issues.total == 0,
        "scope": scope,
        "segments_checked": segments_checked,
        "snapshots_checked": snapshots_checked,
        "total_issues": issues.total,
        "issues": issues.items,
        "issues_truncated": issues.total > len(issues.items),
    }
    if manifests is not None:
        result["manifests"] = manifests
    return result


def verify_existing_archive(device_root: Path | str, device_id: str | None = None, *,
                            max_issues: int = MAX_ISSUES) -> dict[str, Any]:
    """Read-only audit of every manifest under ``<device_root>/sessions/*``.

    Checks segment existence/regular-file/size/SHA-256 against the manifest,
    and snapshot existence/SHA-256/line-count when the manifest marks a
    snapshot complete.  Never writes, deletes or repairs anything.
    """

    root = Path(device_root)
    issues = _Issues(max_issues)
    manifests = 0
    segments_checked = 0
    snapshots_checked = 0
    sessions_root = root / "sessions"
    try:
        manifest_paths = sorted(sessions_root.glob("*/manifest.json"))
    except OSError as exc:
        issues.add(kind="archive_unreadable", path=str(sessions_root),
                   message=f"无法枚举归档目录：{type(exc).__name__}")
        return _verify_result(issues, scope="existing-archive", manifests=0)

    for manifest_path in manifest_paths:
        try:
            if manifest_path.is_symlink() or not manifest_path.is_file():
                issues.add(kind="not_regular_file", path=str(manifest_path),
                           message="manifest.json 不是普通文件（符号链接/目录），拒绝读取")
                continue
        except OSError:
            continue
        manifests += 1
        session_dir = manifest_path.parent
        try:
            with manifest_path.open("r", encoding="utf-8") as stream:
                manifest = json.load(stream)
        except (OSError, ValueError) as exc:
            issues.add(kind="manifest_invalid", path=str(manifest_path),
                       message=f"manifest 无法读取或不是有效 JSON：{type(exc).__name__}")
            continue
        if not isinstance(manifest, dict):
            issues.add(kind="manifest_invalid", path=str(manifest_path),
                       message="manifest 顶层不是 JSON 对象")
            continue

        sid = manifest.get("session_id") if isinstance(manifest.get("session_id"), str) else session_dir.name
        if isinstance(manifest.get("session_id"), str) and manifest["session_id"] != session_dir.name:
            issues.add(kind="manifest_session_mismatch", path=str(manifest_path), session_id=sid,
                       message=f"manifest.session_id={manifest['session_id']!r} 与目录名不一致")
        if device_id is not None and manifest.get("device_id") not in (None, device_id):
            issues.add(kind="manifest_device_mismatch", path=str(manifest_path), session_id=sid,
                       expected=device_id, actual=manifest.get("device_id"),
                       message="manifest.device_id 与当前 device_id 不一致")

        raw_segments = manifest.get("segments")
        if isinstance(raw_segments, list):
            for entry in raw_segments:
                segments_checked += 1
                if not isinstance(entry, dict):
                    issues.add(kind="manifest_entry_invalid", path=str(manifest_path), session_id=sid,
                               message="manifest.segments 条目不是对象")
                    continue
                name = entry.get("name")
                try:
                    safe_name = safe_segment_filename(name)
                except HistorySyncError as exc:
                    issues.add(kind="unsafe_segment_name", path=str(manifest_path), session_id=sid,
                               name=str(name), message=str(exc))
                    continue
                target = session_dir / "recordings" / safe_name
                try:
                    if target.is_symlink() or (target.exists() and not target.is_file()):
                        issues.add(kind="not_regular_file", path=str(target), session_id=sid,
                                   name=safe_name, message="归档目标不是普通文件（符号链接/目录）")
                        continue
                    exists = target.is_file()
                except OSError:
                    exists = False
                if not exists:
                    issues.add(kind="missing", path=str(target), session_id=sid,
                               name=safe_name, message="manifest 记录的分段文件不存在")
                    continue
                try:
                    stat = target.stat()
                    actual_sha = _hash_file(target, ("sha256",))["sha256"]
                except OSError as exc:
                    issues.add(kind="unreadable", path=str(target), session_id=sid,
                               name=safe_name, message=f"分段文件不可读：{type(exc).__name__}")
                    continue
                expected_size = entry.get("size")
                if type(expected_size) is int and stat.st_size != expected_size:
                    issues.add(kind="size_mismatch", path=str(target), session_id=sid,
                               name=safe_name, expected=expected_size, actual=stat.st_size,
                               message="本地分段大小与 manifest 不一致")
                expected_sha = _normalize_sha256(entry.get("sha256"))
                if not expected_sha:
                    issues.add(kind="manifest_digest_missing", path=str(target), session_id=sid,
                               name=safe_name,
                               message="manifest 分段条目缺少有效 SHA-256，无法核对本地文件")
                elif actual_sha != expected_sha:
                    issues.add(kind="sha256_mismatch", path=str(target), session_id=sid,
                               name=safe_name, expected=expected_sha, actual=actual_sha,
                               message="本地分段 SHA-256 与 manifest 不一致")

        for key in ("events", "samples"):
            info = manifest.get(key)
            if not isinstance(info, dict) or info.get("complete") is not True:
                continue
            file_name = info.get("file") or f"{key}.jsonl"
            path = _safe_entry_path(session_dir, file_name)
            if path is None:
                issues.add(kind="unsafe_snapshot_name", path=str(manifest_path), session_id=sid,
                           name=str(file_name), message="manifest 快照文件名不合法")
                continue
            snapshots_checked += 1
            try:
                if path.is_symlink() or (path.exists() and not path.is_file()):
                    issues.add(kind="not_regular_file", path=str(path), session_id=sid,
                               name=str(file_name), message="快照不是普通文件（符号链接/目录）")
                    continue
                exists = path.is_file()
            except OSError:
                exists = False
            if not exists:
                issues.add(kind="missing", path=str(path), session_id=sid, name=str(file_name),
                           message="manifest 记录的快照文件不存在")
                continue
            try:
                actual_sha, line_count = _hash_jsonl(path)
            except OSError as exc:
                issues.add(kind="unreadable", path=str(path), session_id=sid, name=str(file_name),
                           message=f"快照文件不可读：{type(exc).__name__}")
                continue
            expected_sha = _normalize_sha256(info.get("sha256"))
            if not expected_sha:
                issues.add(kind="manifest_digest_missing", path=str(path), session_id=sid,
                           name=str(file_name),
                           message="manifest 快照缺少有效 SHA-256，无法核对本地文件")
            elif actual_sha != expected_sha:
                issues.add(kind="sha256_mismatch", path=str(path), session_id=sid,
                           name=str(file_name), expected=expected_sha, actual=actual_sha,
                           message="本地快照 SHA-256 与 manifest 不一致")
            expected_count = info.get("count")
            if type(expected_count) is int and expected_count != line_count:
                issues.add(kind="count_mismatch", path=str(path), session_id=sid,
                           name=str(file_name), expected=expected_count, actual=line_count,
                           message="本地快照行数与 manifest 记录不一致")

    return _verify_result(issues, scope="existing-archive", manifests=manifests,
                          segments_checked=segments_checked, snapshots_checked=snapshots_checked)


def verify_report_outputs(report, device_root: Path | str, *,
                          max_issues: int = MAX_ISSUES) -> dict[str, Any]:
    """Read-only check of files written/reused by this sync run.

    For every downloaded/skipped segment in *report*: file existence, regular
    file, size and SHA-256 against the report.  For every archived/skipped
    events/samples snapshot: SHA-256 and JSONL line count against the report.
    Never writes, deletes or repairs anything.
    """

    root = Path(device_root)
    try:
        root_resolved = root.resolve()
    except OSError:
        root_resolved = root
    issues = _Issues(max_issues)
    segments_checked = 0
    snapshots_checked = 0

    for sreport in getattr(report, "sessions", None) or []:
        sid = str(getattr(sreport, "session_id", "") or "")
        if not sid:
            continue
        directory = getattr(sreport, "directory", "") or ""
        session_dir = Path(directory) if directory else (root / "sessions" / sid)
        try:
            session_dir.resolve().relative_to(root_resolved)
        except (OSError, ValueError):
            issues.add(kind="outside_archive", path=str(session_dir), session_id=sid,
                       message="报告中的会话目录不在当前 device_root 内，跳过校验")
            continue

        for seg in getattr(sreport, "segments", None) or []:
            if getattr(seg, "status", "") not in ("downloaded", "skipped"):
                continue
            segments_checked += 1
            name = str(getattr(seg, "name", "") or "")
            raw_path = getattr(seg, "path", "") or ""
            path = Path(raw_path) if raw_path else (session_dir / "recordings" / name)
            try:
                path.resolve().relative_to(session_dir.resolve())
            except (OSError, ValueError):
                issues.add(kind="outside_archive", path=str(path), session_id=sid, name=name,
                           message="报告中的分段路径不在会话目录内，跳过校验")
                continue
            try:
                if path.is_symlink() or (path.exists() and not path.is_file()):
                    issues.add(kind="not_regular_file", path=str(path), session_id=sid, name=name,
                               message="归档分段不是普通文件（符号链接/目录）")
                    continue
                exists = path.is_file()
            except OSError:
                exists = False
            if not exists:
                issues.add(kind="missing", path=str(path), session_id=sid, name=name,
                           message="报告中的分段文件不存在")
                continue
            try:
                stat = path.stat()
                actual_sha = _hash_file(path, ("sha256",))["sha256"]
            except OSError as exc:
                issues.add(kind="unreadable", path=str(path), session_id=sid, name=name,
                           message=f"归档分段不可读：{type(exc).__name__}")
                continue
            expected_size = getattr(seg, "size", None)
            if type(expected_size) is int and stat.st_size != expected_size:
                issues.add(kind="size_mismatch", path=str(path), session_id=sid, name=name,
                           expected=expected_size, actual=stat.st_size,
                           message="归档分段大小与本次报告不一致")
            expected_sha = _normalize_sha256(getattr(seg, "sha256", ""))
            if not expected_sha:
                issues.add(kind="digest_missing", path=str(path), session_id=sid, name=name,
                           message="本次报告的分段条目缺少有效 SHA-256，无法复核")
            elif actual_sha != expected_sha:
                issues.add(kind="sha256_mismatch", path=str(path), session_id=sid, name=name,
                           expected=expected_sha, actual=actual_sha,
                           message="校验时分段 SHA-256 与本次报告不一致")

        for key in ("events", "samples"):
            info = getattr(sreport, key, None)
            if not isinstance(info, dict) or info.get("status") not in ("archived", "skipped"):
                continue
            snapshots_checked += 1
            file_name = f"{key}.jsonl"
            path = session_dir / file_name
            try:
                if path.is_symlink() or (path.exists() and not path.is_file()):
                    issues.add(kind="not_regular_file", path=str(path), session_id=sid,
                               name=file_name, message="同步快照不是普通文件（符号链接/目录）")
                    continue
                exists = path.is_file()
            except OSError:
                exists = False
            if not exists:
                issues.add(kind="missing", path=str(path), session_id=sid, name=file_name,
                           message="本次同步报告中的快照文件不存在")
                continue
            try:
                actual_sha, line_count = _hash_jsonl(path)
            except OSError as exc:
                issues.add(kind="unreadable", path=str(path), session_id=sid, name=file_name,
                           message=f"同步快照不可读：{type(exc).__name__}")
                continue
            expected_sha = _normalize_sha256(info.get("sha256"))
            if not expected_sha:
                issues.add(kind="digest_missing", path=str(path), session_id=sid, name=file_name,
                           message="本次报告的同步快照缺少有效 SHA-256，无法复核")
            elif actual_sha != expected_sha:
                issues.add(kind="sha256_mismatch", path=str(path), session_id=sid, name=file_name,
                           expected=expected_sha, actual=actual_sha,
                           message="校验时快照 SHA-256 与本次报告不一致")
            expected_count = info.get("count")
            if type(expected_count) is int and expected_count != line_count:
                issues.add(kind="count_mismatch", path=str(path), session_id=sid, name=file_name,
                           expected=expected_count, actual=line_count,
                           message="同步快照行数与本次报告不一致")

    return _verify_result(issues, scope="sync-outputs",
                          segments_checked=segments_checked, snapshots_checked=snapshots_checked)


# ---------------------------------------------------------------------------
# Report adapters (tolerate minimal/fake report objects and older fields)
# ---------------------------------------------------------------------------


def _report_counts(report) -> dict[str, Any]:
    fn = getattr(report, "counts", None)
    if callable(fn):
        try:
            value = fn()
        except Exception:  # pragma: no cover - defensive adapter
            value = None
        if isinstance(value, Mapping):
            return dict(value)
    return {}


def _report_integrity(report) -> dict[str, Any]:
    """Return ``report.integrity`` when available, else derive the same shape."""

    value = getattr(report, "integrity", None)
    if isinstance(value, Mapping):
        return dict(value)
    segments = [seg for session in (getattr(report, "sessions", None) or [])
                for seg in (getattr(session, "segments", None) or [])]
    archived = [seg for seg in segments if getattr(seg, "status", "") in ("downloaded", "skipped")]
    failed = [seg for seg in segments if getattr(seg, "status", "") == "failed"]
    server = sum(1 for seg in archived if bool(getattr(seg, "hash_verified", False)))
    manifest = sum(1 for seg in archived
                   if not bool(getattr(seg, "hash_verified", False))
                   and bool(getattr(seg, "manifest_hash_verified", False)))
    unverified = len(archived) - server - manifest
    skipped_without_digest = sum(
        1 for seg in archived
        if getattr(seg, "status", "") == "skipped"
        and not (bool(getattr(seg, "hash_verified", False))
                 or bool(getattr(seg, "manifest_hash_verified", False))))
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


def _snapshot_brief(info: Any) -> dict[str, Any] | None:
    if not isinstance(info, Mapping):
        return None
    out: dict[str, Any] = {"status": info.get("status")}
    for key in ("count", "total", "sha256", "error"):
        if key in info and info[key] is not None:
            out[key] = info[key]
    source = info.get("hash_source")
    if source is not None:
        out["hash_source"] = source
    for flag in ("hash_verified", "manifest_hash_verified"):
        if flag in info:
            out[flag] = bool(info[flag])
    return out


def _compact_sessions(report) -> list[dict[str, Any]]:
    compact: list[dict[str, Any]] = []
    for sreport in getattr(report, "sessions", None) or []:
        segments = list(getattr(sreport, "segments", None) or [])
        compact.append({
            "session_id": getattr(sreport, "session_id", ""),
            "status": getattr(sreport, "status", ""),
            "directory": getattr(sreport, "directory", ""),
            "segments": {
                "downloaded": sum(1 for seg in segments if getattr(seg, "status", "") == "downloaded"),
                "skipped": sum(1 for seg in segments if getattr(seg, "status", "") == "skipped"),
                "failed": sum(1 for seg in segments if getattr(seg, "status", "") == "failed"),
            },
            "events": _snapshot_brief(getattr(sreport, "events", None)),
            "samples": _snapshot_brief(getattr(sreport, "samples", None)),
            "errors": len(getattr(sreport, "errors", None) or []),
        })
    return compact


# ---------------------------------------------------------------------------
# Summary assembly / execution
# ---------------------------------------------------------------------------


def _base_summary(args: argparse.Namespace) -> dict[str, Any]:
    return {
        "schema": SCHEMA,
        "tool": TOOL,
        "version": PACKAGE_VERSION,
        "ok": False,
        "mode": "dry-run" if bool(getattr(args, "dry_run", False)) else "sync",
        "exit_code": None,
        "started_at": _utc_now(),
        "finished_at": None,
        "elapsed_ms": None,
        "edge": {
            "url": getattr(args, "edge", None),
            "device_id": None,
            "device_id_source": None,
            "device_name": getattr(args, "device_name", None),
            "direct_required": True,
            "notes": [HOST_EDGE_NOTE],
        },
        "destination": getattr(args, "dest", None),
        "archive_root": None,
        "options": {
            "sessions": True,
            "recordings": True,
            "events": bool(getattr(args, "events", True)),
            "samples": bool(getattr(args, "samples", False)),
            "verify": bool(getattr(args, "verify", False)),
            "dry_run": bool(getattr(args, "dry_run", False)),
            "quiet": bool(getattr(args, "quiet", False)),
        },
        "auth": {"mode": "none", "token_present": False, "token_file": None},
        "report_path": None,
        "report_written": False,
        "report_ok": None,
        "counts": None,
        "integrity": None,
        "sessions": [],
        "errors": [],
        "warnings": [],
        "plan": None,
        "verification": None,
        "error": None,
    }


def _collect_warnings(args: argparse.Namespace, *, device_id: str, edge_url: str,
                      token_present: bool) -> list[str]:
    warnings: list[str] = []
    if args.samples:
        warnings.append(
            "已启用 --samples：将额外请求 /api/v1/history/samples 并写入 samples.jsonl，"
            "耗时/体积可能明显增大（默认关闭）。"
        )
    if not token_present:
        warnings.append(
            "未提供 --token-file：请求将不带 Authorization 头（无令牌）；"
            "若 Edge 已启用配对鉴权，将返回 401。"
        )
    if isinstance(device_id, str) and device_id.lower().startswith("edge-"):
        warnings.append(
            f"device_id {device_id!r} 形如 Host 工作区别名 edge-...：Host 的 /api/v1/recordings/{{filename}} "
            "只读本机录制目录、不代理远端 Edge 录制。完整归档请直连 Edge，并使用 Edge /api/v1/workspace "
            "返回的 device_id（通常 serial-... 或 <edge_id>-mcu）；若当前 --edge 指向 Host，请改为 Edge 地址。"
        )
    if isinstance(edge_url, str) and edge_url.lower().startswith("http://"):
        warnings.append(
            "--edge 使用明文 HTTP：仅回环主机预览可用；远程 Edge 必须使用 HTTPS（Token 不会经明文 HTTP 发送）。"
        )
    return warnings


def _verification_block(before: Mapping[str, Any], after: Mapping[str, Any] | None) -> dict[str, Any]:
    ok = bool(before.get("ok")) and (after is None or bool(after.get("ok")))
    return {"enabled": True, "ok": ok, "before": dict(before),
            "after": dict(after) if isinstance(after, Mapping) else None,
            "note": VERIFY_NOTE}


def _resolve_destination(raw: str) -> Path:
    try:
        destination = Path(raw).expanduser().resolve()
    except (OSError, RuntimeError) as exc:
        raise _CliError("setup", f"destination 无效：{exc}", kind="HistorySyncConfigError",
                        exit_code=EXIT_USAGE) from None
    try:
        if destination.exists() and not destination.is_dir():
            raise _CliError("setup", "destination 已存在但不是目录", kind="HistorySyncConfigError",
                            exit_code=EXIT_USAGE)
    except OSError as exc:
        raise _CliError("setup", f"destination 无效：{type(exc).__name__}",
                        kind="HistorySyncConfigError", exit_code=EXIT_USAGE) from None
    return destination


def run(args: argparse.Namespace) -> int:
    """Execute one parsed invocation and always emit one summary JSON."""

    started_mono = time.monotonic()
    summary = _base_summary(args)
    token = ""
    log_state = None
    phase = "arguments"
    exit_code = EXIT_ERROR

    try:
        _validate_args(args)
        token, auth = load_token_file(args.token_file)
        summary["auth"] = auth
        log_state = _install_progress_handler(token, quiet=bool(args.quiet))

        dest_path = _resolve_destination(args.dest)
        summary["destination"] = str(dest_path)

        phase = "resolve"
        if args.device_id is not None:
            device_id = args.device_id
            device_id_source = "explicit"
        else:
            try:
                device_id = resolve_device_id(
                    args.edge, ca_file=(args.ca or None), token=token, name=args.device_name)
            except HistorySyncConfigError as exc:
                raise _CliError("resolve", _redact_text(str(exc), token),
                                kind="HistorySyncConfigError", exit_code=EXIT_USAGE) from None
            device_id_source = "resolved"
        summary["edge"].update(device_id=device_id, device_id_source=device_id_source)

        phase = "setup"
        history = HistorySync(
            args.edge,
            device_id=device_id,
            destination=dest_path,
            ca_file=(args.ca or None),
            token=token,
            include_samples=bool(args.samples),
            include_events=bool(args.events),
        )
        device_id = str(getattr(history, "device_id", device_id))
        edge_url = str(getattr(history, "base_url", args.edge.strip().rstrip("/")))
        device_root = Path(getattr(history, "device_root", dest_path / device_id))
        summary["edge"].update(url=edge_url, device_id=device_id)
        summary["archive_root"] = str(device_root)

        warnings = _collect_warnings(args, device_id=device_id, edge_url=edge_url,
                                     token_present=bool(token))
        summary["warnings"] = warnings
        for warning in warnings:
            _eprint(f"警告：{_redact_text(warning, token)}")

        if args.dry_run:
            phase = "plan"
            plan = plan_dry_run(history, include_events=bool(args.events),
                                include_samples=bool(args.samples))
            summary["plan"] = plan
            summary["counts"] = plan["counts"]
            summary["sessions"] = plan["sessions"]
            summary["errors"] = list(plan.get("errors") or [])
            exit_code = EXIT_OK if plan["ok"] else EXIT_INCOMPLETE
            plan_error: dict[str, Any] | None = None
            if not plan["ok"]:
                plan_error = {
                    "type": "plan_incomplete",
                    "phase": "plan",
                    "message": (f"dry-run 规划发现 {len(summary['errors'])} 个问题；"
                                "未下载/未改写任何文件，详见 plan.sessions/errors"),
                }
                _eprint("错误：" + plan_error["message"])

            if args.verify:
                phase = "verify_before"
                before = verify_existing_archive(device_root, device_id)
                summary["verification"] = _verification_block(before, None)
                if not before["ok"]:
                    exit_code = EXIT_INCOMPLETE
                    plan_error = {
                        "type": "verification_failed",
                        "phase": "verify_before",
                        "message": (f"本地归档校验发现 {before['total_issues']} 处不一致"
                                    "（dry-run 只读，不修复/不删除）；详见 verification.before.issues"),
                    }
                    _eprint("错误：" + plan_error["message"])
            summary["error"] = plan_error
            return exit_code

        before: dict[str, Any] | None = None
        if args.verify:
            phase = "verify_before"
            before = verify_existing_archive(device_root, device_id)
            if not before["ok"]:
                summary["verification"] = _verification_block(before, None)
                raise _CliError(
                    "verify_before",
                    (f"本地归档校验发现 {before['total_issues']} 处不一致，未执行同步"
                     "（不删除、不修复任何文件）；详见 verification.before.issues"),
                    kind="verification_failed", exit_code=EXIT_INCOMPLETE,
                )

        phase = "sync"
        report = history.sync(include_samples=bool(args.samples),
                              include_events=bool(args.events), save_report=True)
        report_ok = bool(getattr(report, "ok", False))
        report_path = dest_path / "sync-report.json"
        summary["report_path"] = str(report_path)
        summary["report_written"] = True
        summary["report_ok"] = report_ok
        summary["counts"] = _report_counts(report)
        summary["integrity"] = _report_integrity(report)
        summary["sessions"] = _compact_sessions(report)
        summary["errors"] = list(getattr(report, "errors", None) or [])

        after: dict[str, Any] | None = None
        if args.verify:
            phase = "verify_after"
            assert before is not None
            after = verify_report_outputs(report, device_root)
            summary["verification"] = _verification_block(before, after)

        counts_segments = (summary["counts"] or {}).get("segments") or {}
        failed_segments = int(counts_segments.get("failed", 0) or 0)
        if failed_segments:
            hint = (
                "存在分段下载/校验失败；若 --edge 指向 Host，请注意 Host 的 /recordings 只读本机录制目录、"
                "不代理远端 Edge；完整归档请直连 Edge。"
            )
            summary["warnings"].append(hint)
            _eprint("警告：" + _redact_text(hint, token))

        verification_bad = bool(args.verify and after is not None and not after["ok"])
        if verification_bad:
            exit_code = EXIT_INCOMPLETE
            assert after is not None
            if report_ok:
                message = (f"同步后校验发现 {after['total_issues']} 处不一致；仅报告，"
                           "不删除/不修复任何文件；详见 verification.after.issues")
            else:
                message = (f"同步报告未完整（report.ok=false，{len(summary['errors'])} 个错误）"
                           f"且同步后校验发现 {after['total_issues']} 处不一致；"
                           "详见 errors 与 verification.after.issues")
            summary["error"] = {"type": "verification_failed", "phase": "verify_after",
                                "message": message}
            _eprint("错误：" + _redact_text(message, token))
        elif not report_ok:
            exit_code = EXIT_INCOMPLETE
            message = (f"同步完成但同步报告未完整（report.ok=false，{len(summary['errors'])} 个错误）；"
                       f"详见 errors 与 {report_path}")
            summary["error"] = {"type": "report_incomplete", "phase": "sync", "message": message}
            _eprint("错误：" + _redact_text(message, token))
        else:
            exit_code = EXIT_OK
        return exit_code

    except _CliError as exc:
        exit_code = exc.exit_code
        message = _redact_text(exc.message, token)
        summary["error"] = {"type": exc.kind, "phase": exc.phase, "message": message}
        _eprint("错误：" + message)
    except HistorySyncConfigError as exc:
        exit_code = EXIT_USAGE if phase in ("arguments", "resolve", "setup") else EXIT_ERROR
        message = _redact_text(str(exc), token)
        summary["error"] = {"type": type(exc).__name__, "phase": phase, "message": message}
        _eprint("错误：" + message)
    except HistorySyncPathError as exc:
        exit_code = EXIT_USAGE if phase in ("arguments", "resolve", "setup") else EXIT_ERROR
        message = _redact_text(str(exc), token)
        summary["error"] = {"type": type(exc).__name__, "phase": phase, "message": message}
        _eprint("错误：" + message)
    except HistorySyncError as exc:
        exit_code = EXIT_ERROR
        message = _redact_text(str(exc), token)
        summary["error"] = {"type": type(exc).__name__, "phase": phase, "message": message}
        if phase == "sync" and "/recordings/" in message:
            hint = (
                "下载路径失败提示：若 --edge 指向 Host，Host 的 /recordings 只读本机录制目录、"
                "不代理远端 Edge；完整归档请直连 Edge。"
            )
            summary["warnings"].append(hint)
            _eprint("警告：" + hint)
        _eprint("错误：" + message)
    except KeyboardInterrupt:
        exit_code = EXIT_INTERRUPTED
        message = ("用户中断；未完成的分段可能保留 .part，sync-report.json/manifest 以实际落盘为准；"
                   "本工具不删除任何归档文件")
        summary["error"] = {"type": "KeyboardInterrupt", "phase": phase, "message": message}
        _eprint("已中断：" + message)
    except Exception as exc:  # unexpected bug or OS error: still emit summary
        exit_code = EXIT_ERROR
        message = _redact_text(f"{type(exc).__name__}: {exc}", token)
        summary["error"] = {"type": type(exc).__name__, "phase": phase, "message": message}
        _eprint("错误：" + message)
    finally:
        _remove_progress_handler(log_state)
        summary["finished_at"] = _utc_now()
        summary["elapsed_ms"] = int(round((time.monotonic() - started_mono) * 1000))
        summary["exit_code"] = exit_code
        summary["ok"] = exit_code == EXIT_OK
        _print_summary(summary, token)
    return exit_code


def _usage_summary(message: str, raw_argv: list[str]) -> dict[str, Any]:
    mode = "dry-run" if "--dry-run" in raw_argv else "sync"
    return {
        "schema": SCHEMA,
        "tool": TOOL,
        "version": PACKAGE_VERSION,
        "ok": False,
        "mode": mode,
        "exit_code": EXIT_USAGE,
        "started_at": None,
        "finished_at": _utc_now(),
        "elapsed_ms": None,
        "edge": {
            "url": None,
            "device_id": None,
            "device_id_source": None,
            "device_name": None,
            "direct_required": True,
            "notes": [HOST_EDGE_NOTE],
        },
        "destination": None,
        "archive_root": None,
        "options": {},
        "auth": {"mode": "none", "token_present": False, "token_file": None},
        "report_path": None,
        "report_written": False,
        "report_ok": None,
        "counts": None,
        "integrity": None,
        "sessions": [],
        "errors": [],
        "warnings": [],
        "plan": None,
        "verification": None,
        "error": {"type": "arguments", "phase": "arguments", "message": message},
    }


def main(argv: list[str] | None = None) -> int:
    """CLI entry point; returns the process exit code and always prints summary JSON."""

    _configure_stdio()
    parser = build_parser()
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    try:
        args = parser.parse_args(raw_argv)
    except _UsageError as exc:
        message = _redact_text(str(exc), "")
        try:
            sys.stderr.write(parser.format_usage())
        except (OSError, ValueError):
            pass
        _eprint("错误：" + message)
        _print_summary(_usage_summary(message, raw_argv), "")
        return EXIT_USAGE
    except SystemExit as exc:  # --help / --version
        code = exc.code
        if code is None:
            return EXIT_OK
        return code if isinstance(code, int) else EXIT_USAGE
    return run(args)


if __name__ == "__main__":
    raise SystemExit(main())
