"""Standard-library MCP stdio server for SmartCar Debug.

Run with::

    python -m smartcar_debug.mcp_server --base-url http://127.0.0.1:8765

The transport is newline-delimited JSON-RPC 2.0 on stdin/stdout, as used by
the MCP stdio transport.  Only protocol messages are written to stdout; logs
go to stderr.  The official ``mcp`` SDK is not required.

Implemented methods: ``initialize``, ``ping``, ``tools/list`` and
``tools/call``.  Server notifications (``notifications/initialized`` etc.) are
ignored without a response.

Besides the gateway-backed tools from :mod:`smartcar_debug.mcp_tools`, the
server exposes the three read-only/null-persisting variable-annotation tools
from :mod:`smartcar_debug.annotation_mcp` (``smartcar_search_annotations``,
``smartcar_get_annotation``, ``smartcar_suggest_annotation``).  Those read the
gateway's local SQLite data directory (``--data-dir`` / ``SMARTCAR_MCP_DATA_DIR``)
through one ``VariableAnnotations`` instance created at startup; the optional
``smartcar_annotate_variable`` write prototype is never registered here.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import signal
import sqlite3
import sys
from typing import Any, TextIO

from . import __version__
from .annotation_mcp import (
    ANNOTATION_TOOL_NAMES,
    AnnotationToolkit,
    annotation_tool_definitions,
)
from .annotations import VariableAnnotations
from .mcp_tools import (
    DEFAULT_HISTORY_BASE,
    HISTORY_RESOURCES,
    SERVER_NAME,
    TOOL_NAMES,
    McpToolkit,
    ToolError,
    UrllibGatewayClient,
    default_history_routes,
    tool_definitions,
)
from .store import Store


SUPPORTED_PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")
DEFAULT_PROTOCOL_VERSION = "2024-11-05"
JSONRPC_VERSION = "2.0"
DEFAULT_ANNOTATION_DATA_DIR = Path.home() / ".smartcar-debug" / "host"

PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603

INSTRUCTIONS = (
    "触发指令由网关本机操作员短时解锁。MCP 不提供解锁、发车或触发工具，调参授权也不包含这些操作。"
    "source_transport 为 local_socket 时使用自动注册的变量，不能绑定或同步 ELF，也没有 MCU 参数 Flash。"
    "SmartCar Debug MCP：通过网关 API 查询固件变量、实时值、LOG 与 P1 录制历史，并可为 AI 自己"
    "建立限时采样/LOG 订阅（固定 15 秒 TTL，需续约，退出自动释放；不改人工方案/持久 Watch）。"
    "用户明确要求管理共享组时，先 smartcar_list_groups，使用返回的 context 调用 "
    "smartcar_create_group / smartcar_update_group / smartcar_delete_group。update_group 的 group_id 可传 ID 数组，一次增删多个组的变量和 LOG，保留原有周期。"
    "组成员、周期和默认设置会保存，变量与日志独立开关。普通采样用 AI 自己的限时订阅。"
    "smartcar_write_parameters 默认关闭，仅允许修改工作台中勾选的变量；persist=true 时同一授权也允许"
    "读写后的 Flash 保存，并可查看或移除启动覆盖项。smartcar_set_write_permissions 可管理同一授权集合。"
    "建议先调用 smartcar_status / smartcar_list_devices。历史工具 smartcar_query_history "
    "依赖 P1 路由，未接线时返回 P1_HISTORY_UNAVAILABLE。指定 filters.device_id 和 "
    "filters.scope=library 可跨设备查看同一网关的历史录制。"
    "设备、固件索引、完整方案、录制/保留策略、PC 归档、CSV 导出及标注 CRUD 分别由 "
    "smartcar_control_device / smartcar_manage_firmware / smartcar_manage_scheme / "
    "smartcar_control_recording / smartcar_manage_retention / smartcar_archive_history / "
    "smartcar_export_history / smartcar_manage_annotation 提供。"
    "连接实体 UART 请在 connect 指定 transport=uart 和正确波特率，查看设备 link_budget 后设置采样周期。"
    "Linux SPI 仅恢复已配置的 Edge，不通过工具选择总线或片选。"
    "固件 import_elf 可在设备离线时导入电脑。sync_edge 仅同步到当前选中且在线的远程 MCU，绑定前请核对构建标识。"
    "smartcar_organize_variables 可将匹配变量批量加入一个或多个分组合并追加标注标签，"
    "支持 dry_run 预览。"
    "变量标注工具 smartcar_search_annotations / smartcar_get_annotation 只读本地网关数据目录"
    "（与网关同一 --data-dir / data_dir）中的已保存标注；smartcar_suggest_annotation 只生成候选、"
    "不落库、需人工确认。候选使用本地规则。MCP 不启动云端标注任务，也不读取模型密钥。"
    "旧的 smartcar_annotate_variable 原型不注册。标注 CRUD、恢复和远端"
    "香橙派标注库统一使用 smartcar_manage_annotation，覆盖受保护标注仍需要显式 force。"
)


def _jsonrpc_result(request_id: Any, result: Any) -> dict:
    return {"jsonrpc": JSONRPC_VERSION, "id": request_id, "result": result}


def _jsonrpc_error(request_id: Any, code: int, message: str, *, data: Any = None) -> dict:
    error: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        error["data"] = data
    return {"jsonrpc": JSONRPC_VERSION, "id": request_id, "error": error}


class McpStdioServer:
    """Protocol handling for the stdio JSON-RPC transport.

    ``guidance`` text is only emitted to stderr when startup logging is on;
    stdout is reserved for JSON-RPC responses.
    """

    def __init__(self, toolkit: McpToolkit, *, annotation_toolkit: AnnotationToolkit | None = None,
                 stdin: TextIO | None = None,
                 stdout: TextIO | None = None, stderr: TextIO | None = None,
                 server_name: str = SERVER_NAME, server_version: str = __version__):
        self.toolkit = toolkit
        # Optional read-only annotation toolkit built once at startup from the
        # gateway data directory (see build_annotation_toolkit).  When omitted,
        # the server keeps the legacy gateway-only tool surface.
        self.annotation_toolkit = annotation_toolkit
        self.stdin = stdin if stdin is not None else sys.stdin
        self.stdout = stdout if stdout is not None else sys.stdout
        self.stderr = stderr if stderr is not None else sys.stderr
        self.server_name = server_name
        self.server_version = server_version
        self.initialized = False
        self.protocol_version: str | None = None
        self.client_info: Any = None

    # -- output ------------------------------------------------------------

    def _emit(self, response: dict) -> None:
        self.stdout.write(json.dumps(response, ensure_ascii=False, separators=(",", ":"),
                                    default=str) + "\n")
        self.stdout.flush()

    def _log(self, message: str) -> None:
        try:
            self.stderr.write(f"[smartcar-mcp] {message}\n")
            self.stderr.flush()
        except (OSError, ValueError):
            pass

    # -- lifecycle ---------------------------------------------------------

    def _initialize(self, params: dict) -> dict:
        requested = params.get("protocolVersion")
        version = (requested if isinstance(requested, str)
                   and requested in SUPPORTED_PROTOCOL_VERSIONS
                   else DEFAULT_PROTOCOL_VERSION)
        self.protocol_version = version
        self.initialized = True
        self.client_info = params.get("clientInfo")
        return {
            "protocolVersion": version,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": self.server_name, "version": self.server_version},
            "instructions": INSTRUCTIONS,
        }

    @staticmethod
    def _tool_result(payload: dict, *, is_error: bool) -> dict:
        text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), default=str)
        return {
            "content": [{"type": "text", "text": text}],
            "structuredContent": payload,
            "isError": bool(is_error),
        }

    # -- tool surface ------------------------------------------------------

    def _annotation_tool_names(self) -> tuple[str, ...]:
        """Read-only annotation tools exposed by this server (never the write tool)."""

        return ANNOTATION_TOOL_NAMES if self.annotation_toolkit is not None else ()

    def _all_tool_definitions(self) -> list[dict]:
        tools = tool_definitions()
        if self.annotation_toolkit is not None:
            # Phase-1 MCP wiring is read-only.  Even if a caller hands in an
            # AnnotationToolkit with a write grant configured, the gated
            # prototype write tool is never listed or dispatched by the server.
            tools.extend(annotation_tool_definitions(include_write=False))
        return tools

    def _dispatch_tool(self, name: str, arguments: dict) -> dict:
        if name in self._annotation_tool_names():
            return self.annotation_toolkit.call_tool(name, arguments)
        return self.toolkit.call_tool(name, arguments)

    def _tools_call(self, params: dict, request_id: Any, is_notification: bool) -> dict | None:
        name = params.get("name")
        if not isinstance(name, str) or not name:
            if is_notification:
                return None
            return _jsonrpc_error(request_id, INVALID_PARAMS,
                                  "Invalid params: 缺少工具 name")
        if name not in self._annotation_tool_names() and name not in TOOL_NAMES:
            if is_notification:
                return None
            return _jsonrpc_error(request_id, INVALID_PARAMS, f"Unknown tool: {name}")
        arguments = params.get("arguments", {})
        if arguments is None:
            arguments = {}
        if not isinstance(arguments, dict):
            if is_notification:
                return None
            return _jsonrpc_error(request_id, INVALID_PARAMS,
                                  "Invalid params: arguments 必须是对象")
        try:
            payload = self._dispatch_tool(name, arguments)
            result = self._tool_result(payload, is_error=False)
        except ToolError as exc:
            result = self._tool_result(exc.as_dict(), is_error=True)
        except KeyError:
            if is_notification:
                return None
            return _jsonrpc_error(request_id, INVALID_PARAMS, f"Unknown tool: {name}")
        except Exception as exc:  # noqa: BLE001 - protocol server must stay alive
            self._log(f"tool {name} raised {type(exc).__name__}: {exc}")
            payload = {"ok": False, "error": {
                "code": "INTERNAL_ERROR",
                "message": f"工具执行异常：{type(exc).__name__}: {exc}",
            }}
            result = self._tool_result(payload, is_error=True)
        if is_notification:
            return None
        return _jsonrpc_result(request_id, result)

    def handle_message(self, message: Any) -> dict | None:
        """Handle one decoded JSON-RPC message; return a response or ``None``."""
        if not isinstance(message, dict):
            return _jsonrpc_error(None, INVALID_REQUEST, "Invalid Request: 消息必须是对象")
        has_id = "id" in message
        request_id = message.get("id")
        is_notification = not has_id
        method = message.get("method")
        if message.get("jsonrpc") != JSONRPC_VERSION or not isinstance(method, str) or not method:
            if is_notification:
                return None
            return _jsonrpc_error(request_id, INVALID_REQUEST,
                                  "Invalid Request: jsonrpc 必须是 \"2.0\" 且 method 必须是字符串")
        params = message.get("params", {})
        if params is None:
            params = {}
        if not isinstance(params, dict):
            if is_notification:
                return None
            return _jsonrpc_error(request_id, INVALID_PARAMS,
                                  "Invalid params: params 必须是对象")
        if method == "initialize":
            if is_notification:
                return None
            return _jsonrpc_result(request_id, self._initialize(params))
        if method == "ping":
            if is_notification:
                return None
            return _jsonrpc_result(request_id, {})
        if method == "tools/list":
            if is_notification:
                return None
            return _jsonrpc_result(request_id, {"tools": self._all_tool_definitions()})
        if method == "tools/call":
            return self._tools_call(params, request_id, is_notification)
        if method.startswith("notifications/"):
            return None
        if is_notification:
            return None
        return _jsonrpc_error(request_id, METHOD_NOT_FOUND, f"Method not found: {method}")

    def handle_line(self, line: str) -> list[dict]:
        """Handle one newline-delimited message; return zero or more responses."""
        try:
            message = json.loads(line)
        except (ValueError, RecursionError) as exc:
            return [_jsonrpc_error(None, PARSE_ERROR, f"Parse error: {exc}")]
        if isinstance(message, list):
            if not message:
                return [_jsonrpc_error(None, INVALID_REQUEST, "Invalid Request: 空批量请求")]
            responses: list[dict] = []
            for item in message:
                try:
                    response = self.handle_message(item)
                except Exception as exc:  # noqa: BLE001
                    self._log(f"message raised {type(exc).__name__}: {exc}")
                    item_id = item.get("id") if isinstance(item, dict) and "id" in item else None
                    response = _jsonrpc_error(item_id, INTERNAL_ERROR, "Internal error")
                if response is not None:
                    responses.append(response)
            return responses
        try:
            response = self.handle_message(message)
        except Exception as exc:  # noqa: BLE001
            self._log(f"message raised {type(exc).__name__}: {exc}")
            item_id = message.get("id") if isinstance(message, dict) and "id" in message else None
            response = _jsonrpc_error(item_id, INTERNAL_ERROR, "Internal error")
        return [] if response is None else [response]

    def run(self, stdin: TextIO | None = None, stdout: TextIO | None = None) -> int:
        """Serve until stdin reaches EOF; return 0."""
        source = stdin if stdin is not None else self.stdin
        sink = stdout if stdout is not None else self.stdout
        old_stdout = self.stdout
        self.stdout = sink
        try:
            for line in source:
                if not line or not line.strip():
                    continue
                for response in self.handle_line(line):
                    self._emit(response)
        finally:
            self.stdout = old_stdout
        return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m smartcar_debug.mcp_server",
        description="SmartCar Debug MCP stdio server (no MCP SDK required).",
    )
    parser.add_argument("--base-url", default=None,
                        help="网关地址；默认 env SMARTCAR_MCP_BASE_URL 或 HOST_URL，否则 http://127.0.0.1:8765")
    parser.add_argument("--token", default=None,
                        help="Bearer token（Edge 配对/HTTPS 时使用）；默认 env SMARTCAR_MCP_TOKEN 或 TOKEN")
    parser.add_argument("--ca", default=None,
                        help="HTTPS 私有 CA 文件路径；默认 env SMARTCAR_MCP_CA")
    parser.add_argument("--client-id", default=None,
                        help="AI 身份，自动加 mcp: 前缀；默认 env SMARTCAR_MCP_CLIENT_ID 或随机生成")
    parser.add_argument("--history-base", default=None,
                        help=f"P1 历史 API 基址；默认 {DEFAULT_HISTORY_BASE}；env SMARTCAR_MCP_HISTORY_BASE")
    parser.add_argument("--history-routes", default=None,
                        help='JSON 对象，按资源覆盖历史路由，如 {"sessions":"/api/v1/history/sessions",...}；env SMARTCAR_MCP_HISTORY_ROUTES')
    parser.add_argument("--data-dir", default=None,
                        help="网关数据目录（含 gateway.sqlite3）；默认 env SMARTCAR_MCP_DATA_DIR，否则 "
                             "~/.smartcar-debug/host；标注工具只读该目录，须与网关 --data-dir/配置 data_dir 一致")
    parser.add_argument("--audit-log", help="可选的 RAM 写入结果日志（JSONL），省略时不记录")
    parser.add_argument("--timeout", type=float, default=None,
                        help="网关 HTTP 超时秒数；默认 env SMARTCAR_MCP_TIMEOUT 或 10")
    parser.add_argument("--check", action="store_true",
                        help="只打印一次 smartcar_status JSON 并退出（不进入 stdio 服务）")
    parser.add_argument("--version", action="version",
                        version=f"%(prog)s {__version__} (MCP stdio, no SDK)")
    return parser


def _pick(arg_value: Any, env: dict, *names: str) -> Any:
    if arg_value is not None:
        return arg_value
    for name in names:
        value = env.get(name)
        if value is not None and value != "":
            return value
    return None


def resolve_config(args: argparse.Namespace, env: dict | None = None) -> dict:
    """Merge CLI args with environment (CLI wins).  Pure function for tests."""
    env = dict(os.environ if env is None else env)
    base_url = _pick(getattr(args, "base_url", None), env,
                     "SMARTCAR_MCP_BASE_URL", "HOST_URL") or "http://127.0.0.1:8765"
    token = _pick(getattr(args, "token", None), env,
                  "SMARTCAR_MCP_TOKEN", "TOKEN") or ""
    ca = _pick(getattr(args, "ca", None), env, "SMARTCAR_MCP_CA") or ""
    client_id = _pick(getattr(args, "client_id", None), env, "SMARTCAR_MCP_CLIENT_ID") or None
    history_base = _pick(getattr(args, "history_base", None), env,
                         "SMARTCAR_MCP_HISTORY_BASE") or DEFAULT_HISTORY_BASE
    routes = default_history_routes(history_base)
    cli_base = getattr(args, "history_base", None)
    raw_env_routes = env.get("SMARTCAR_MCP_HISTORY_ROUTES")
    # An explicit --history-base resets the routes from that base, so a stale
    # env override cannot silently win over the CLI.  --history-routes still
    # overrides individual resources afterwards.
    if raw_env_routes and not cli_base:
        try:
            override = json.loads(raw_env_routes)
        except ValueError as exc:
            raise ValueError(f"SMARTCAR_MCP_HISTORY_ROUTES 不是有效 JSON：{exc}") from None
        if not isinstance(override, dict):
            raise ValueError("SMARTCAR_MCP_HISTORY_ROUTES 必须是 JSON 对象")
        for name, route in override.items():
            if name not in HISTORY_RESOURCES:
                raise ValueError(f"SMARTCAR_MCP_HISTORY_ROUTES 含未知资源：{name}")
            if not isinstance(route, str) or not route.strip():
                raise ValueError(f"SMARTCAR_MCP_HISTORY_ROUTES[{name}] 必须是非空字符串")
            routes[name] = route
    cli_routes = getattr(args, "history_routes", None)
    if cli_routes:
        try:
            override = json.loads(cli_routes)
        except ValueError as exc:
            raise ValueError(f"--history-routes 不是有效 JSON：{exc}") from None
        if not isinstance(override, dict):
            raise ValueError("--history-routes 必须是 JSON 对象")
        for name, route in override.items():
            if name not in HISTORY_RESOURCES:
                raise ValueError(f"--history-routes 含未知资源：{name}")
            if not isinstance(route, str) or not route.strip():
                raise ValueError(f"--history-routes[{name}] 必须是非空字符串")
            routes[name] = route
    data_dir = _pick(getattr(args, "data_dir", None), env, "SMARTCAR_MCP_DATA_DIR")
    if not data_dir:
        data_dir = str(DEFAULT_ANNOTATION_DATA_DIR)
    data_dir = os.path.expanduser(str(data_dir))
    raw_timeout = getattr(args, "timeout", None)
    if raw_timeout is None:
        raw_timeout = env.get("SMARTCAR_MCP_TIMEOUT", "10")
    try:
        timeout = float(raw_timeout)
    except (TypeError, ValueError):
        raise ValueError("timeout 必须是数字") from None
    return {
        "base_url": str(base_url),
        "token": str(token),
        "ca": str(ca),
        "client_id": client_id,
        "history_base": history_base,
        "history_routes": routes,
        "data_dir": data_dir,
        "timeout": timeout,
        "audit_log": _pick(args.audit_log, env, "SMARTCAR_MCP_AUDIT_LOG") or None,
    }


def build_toolkit(config: dict) -> McpToolkit:
    client = UrllibGatewayClient(config["base_url"], token=config.get("token", ""),
                                 ca_file=config.get("ca", ""), timeout=config["timeout"])
    return McpToolkit(
        client,
        client_id=config.get("client_id"),
        audit_path=config.get("audit_log"),
        history_base=config.get("history_base", DEFAULT_HISTORY_BASE),
        history_routes=config.get("history_routes"),
    )


def build_annotation_toolkit(config: dict) -> AnnotationToolkit:
    """Open the gateway's local data directory once and bind the read-only tools.

    The stdio server is a separate process from the gateway: it shares the
    gateway's *SQLite data directory* (``--data-dir`` / ``SMARTCAR_MCP_DATA_DIR``)
    rather than calling HTTP annotation routes.  This is called once in
    :func:`main` before the stdio loop starts; the resulting
    ``AnnotationToolkit`` (and its single ``VariableAnnotations``) is reused by
    every ``tools/call``.  No write grant path is ever passed here, so the
    optional write prototype stays closed for MCP clients.
    """

    store = Store(Path(config["data_dir"]))
    try:
        annotations = VariableAnnotations(store)
    except Exception:
        try:
            store.db.close()
        except Exception:  # noqa: BLE001 - keep the original startup error
            pass
        raise
    return AnnotationToolkit(annotations)


def close_annotation_toolkit(toolkit: AnnotationToolkit | None) -> None:
    """Best-effort close of the annotation Store opened by build_annotation_toolkit."""

    if toolkit is None:
        return
    annotations = getattr(toolkit, "annotations", None)
    try:
        close = getattr(annotations, "close", None)
        if callable(close):
            close()
    except Exception:  # noqa: BLE001 - shutdown must continue
        pass
    db = getattr(getattr(annotations, "store", None), "db", None)
    if db is not None:
        try:
            db.close()
        except Exception:  # noqa: BLE001 - shutdown must continue
            pass


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    # Make stdout/stderr UTF-8 before any JSON is printed (notably --check on
    # Windows consoles/pipes whose default code page is not UTF-8), and stdin
    # UTF-8 before the stdio loop.
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError, OSError):
            pass
    try:
        config = resolve_config(args, os.environ)
        toolkit = build_toolkit(config)
    except (ValueError, TypeError) as exc:
        print(f"[smartcar-mcp] 配置错误：{exc}", file=sys.stderr)
        return 2

    if args.check:
        try:
            result = toolkit.call_tool("smartcar_status", {})
        except ToolError as exc:
            result = exc.as_dict()
        except Exception as exc:  # noqa: BLE001
            result = {"ok": False, "error": {"code": "INTERNAL_ERROR", "message": str(exc)}}
        finally:
            try:
                toolkit.close()
            except Exception:  # noqa: BLE001
                pass
        print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
        return 0 if result.get("connected") else 1

    # The annotation tools read the gateway's local SQLite data directory.  Open
    # it once for the lifetime of the stdio server (never per tools/call); a
    # broken/unwritable data directory fails startup loudly instead of silently
    # listing annotation tools that cannot answer.
    try:
        annotation_toolkit = build_annotation_toolkit(config)
    except (OSError, sqlite3.Error, RuntimeError, TypeError, ValueError) as exc:
        print(f"[smartcar-mcp] 标注库初始化失败（data_dir={config['data_dir']}）："
              f"{type(exc).__name__}: {exc}", file=sys.stderr, flush=True)
        try:
            toolkit.close()
        except Exception:  # noqa: BLE001
            pass
        return 2

    server = McpStdioServer(toolkit, annotation_toolkit=annotation_toolkit)
    print(f"[smartcar-mcp] ready base={config['base_url']} client_id={toolkit.client_id} "
          f"write=workbench annotations={config['data_dir']} (read-only)",
          file=sys.stderr, flush=True)
    old_term = None

    def _terminate(signum, frame):  # noqa: ANN001
        raise KeyboardInterrupt

    try:
        old_term = signal.signal(signal.SIGTERM, _terminate)
    except (ValueError, OSError, AttributeError):
        old_term = None
    code = 0
    try:
        code = server.run(sys.stdin, sys.stdout)
    except KeyboardInterrupt:
        code = 130
    except BrokenPipeError:
        code = 0
    finally:
        try:
            report = toolkit.close()
            if report.get("errors"):
                print(f"[smartcar-mcp] close warnings: {report['errors']}", file=sys.stderr)
        except Exception as exc:  # noqa: BLE001
            print(f"[smartcar-mcp] close error: {type(exc).__name__}: {exc}", file=sys.stderr)
        close_annotation_toolkit(annotation_toolkit)
        try:
            if old_term is not None:
                signal.signal(signal.SIGTERM, old_term)
        except (ValueError, OSError, AttributeError):
            pass
    return code


if __name__ == "__main__":
    sys.exit(main())
