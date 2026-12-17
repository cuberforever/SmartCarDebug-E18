#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""SmartCarDebug 1.0.0 - Codex 可抄的 HTTP 最小示例（仅标准库）。

默认是「不联网的 dry-run」，只打印请求计划：

    python examples/codex-api/quickstart.py

只读探测（全部 GET，不含任何写入）：

    python examples/codex-api/quickstart.py --read-only

真实状态变更必须显式加 --allow-write：

    python examples/codex-api/quickstart.py --write-demo --allow-write
    python examples/codex-api/quickstart.py --record-demo --allow-write
    python examples/codex-api/quickstart.py --reconnect --allow-write

范围与边界（与 docs/Codex-后端接入清单.md、1.0.0 当前工作树源码一致）：

* 只对「已经运行的 Host/Edge」发 HTTP，不创建 app、不直接读写数据库。
* 本示例不实现 action=="write"（写参数），也没有任何 Flash 写/擦除/恢复调用；
  GET /flash 只读网关账本。录制与重连属于状态变更，受 --allow-write 保护。
* 不硬编码 token/密码：token 只从环境变量 SMARTCAR_TOKEN 读取，仅用于 HTTPS
  （或本机回环开发地址）；不要把 token 写进命令行、日志或仓库。
* History 的 404/422 按实际状态码分支，不自动重试；404/422/500 不互相伪装。
* 远端方案/组操作收到 409 会重新 GET /workspace、重算三个版本字段并换新
  request_id；422 不自动重试。录制开始不套用自动重试；record_stop 是幂等
  收尾，会用最新快照重试 409。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import ssl
import sys
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlparse
from urllib.request import Request, urlopen

DEFAULT_BASE = "http://127.0.0.1:8765/api/v1"
DEFAULT_CLIENT_ID = "codex-api-example"
HEX32 = re.compile(r"^[0-9a-f]{32}$")
VERSION_CONFLICT_DETAILS = ("工作区版本已更新", "车端方案版本已更新", "订阅组版本已更新")

EPILOG = """\
环境变量（凭据只用环境变量，不写入命令）：
  SMARTCAR_API          网关 API 根地址，默认 http://127.0.0.1:8765/api/v1
  SMARTCAR_TOKEN        Edge 原始配对 token（不是 pairing 配置里的 SHA-256）；仅 HTTPS/回环发送
  SMARTCAR_CA_FILE      可选：HTTPS 自签名/私有 CA 的 PEM 文件
  SMARTCAR_DEVICE_ID    目标设备 key（Host 的 devices[*].device_id / device_schemes 键）；默认取 selected
  SMARTCAR_CLIENT_ID    插件实例级固定 client_id，默认 codex-api-example
  SMARTCAR_DEMO_SCHEME  写演示的新方案名；默认 Codex示例-<UTC时间戳>-<随机4位>
  SMARTCAR_DEMO_KEYS    逗号分隔的 32 位小写 hex 变量 key，覆盖写演示的自动取变量
  SMARTCAR_DEMO_PERIOD_MS  SMARTCAR_DEMO_KEYS 的采样周期（ms），默认 100
  SMARTCAR_HISTORY_VAR_KEYS  逗号分隔的 history samples 变量 key，默认取会话 variables 的前 2 个

常用命令：
  python examples/codex-api/quickstart.py                              # dry-run 全部请求计划
  python examples/codex-api/quickstart.py --read-only                  # 仅 GET 探测
  python examples/codex-api/quickstart.py --dry-run --write-demo       # 仅预览写演示
  python examples/codex-api/quickstart.py --write-demo --allow-write   # 真实新建/加载/整组替换
  python examples/codex-api/quickstart.py --record-demo --allow-write  # 仅 Edge 或 Host 上的 remote 设备
  python examples/codex-api/quickstart.py --reconnect --allow-write    # 重建设备会话
"""


# ---------------------------------------------------------------------------
# HTTP 与错误
# ---------------------------------------------------------------------------


class GatewayError(RuntimeError):
    """连接失败或响应不符合协议（不是 HTTP 业务错误）。"""


class ApiError(GatewayError):
    def __init__(self, status: int, detail: str, method: str, path: str, payload: Any = None):
        super().__init__(f"HTTP {status} {method} {path}: {detail}")
        self.status = status
        self.detail = detail
        self.method = method
        self.path = path
        self.payload = payload


def _decode_json(raw: bytes) -> Any:
    if not raw:
        return None
    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None


def _error_detail(payload: Any, raw: bytes, status: int) -> str:
    if isinstance(payload, dict):
        detail = payload.get("detail")
        if isinstance(detail, str) and detail:
            return detail
        if detail not in (None, "", []):
            return json.dumps(detail, ensure_ascii=False)
    text = raw.decode("utf-8", "replace").strip()
    return text[:500] if text else f"HTTP {status}"


def _short(value: Any, limit: int = 240) -> str:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    return text if len(text) <= limit else text[:limit] + "..."


class Gateway:
    """最小 urllib JSON 客户端。所有请求只带 JSON + 可选 Bearer，不发送 Origin。"""

    def __init__(self, base_url: str, *, token: str | None = None, ca_file: str | None = None,
                 timeout: float = 20.0):
        parsed = urlparse(base_url)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise ValueError("base_url 必须是 http(s)://.../api/v1")
        if parsed.username or parsed.password:
            raise ValueError("base_url 不要包含用户名/密码；凭据请用 SMARTCAR_TOKEN")
        self.base = base_url.rstrip("/")
        self.secure = parsed.scheme == "https"
        self.token = (token or "").strip() or None
        self.timeout = timeout
        host = (parsed.hostname or "").lower()
        if self.token and not self.secure and host not in {"127.0.0.1", "::1", "localhost"}:
            raise ValueError("拒绝把 Bearer token 发往非回环 HTTP；直连 Edge 请用 https://<EDGE_IP>:8765")
        if self.secure:
            try:
                self.ssl_context = ssl.create_default_context(cafile=ca_file or None)
            except (OSError, ssl.SSLError) as exc:
                raise ValueError(f"无法加载 CA 文件 {ca_file!r}: {exc}") from None
        else:
            self.ssl_context = None

    def _url(self, path: str, query: dict[str, Any] | None = None) -> str:
        url = self.base + "/" + path.lstrip("/")
        if query:
            # 注意：var_keys 传入的是单个逗号字符串；urlencode 会编码为 %2C，服务端解码后仍是 "a,b"。
            # 不要用 doseq=True 或重复 query key（var_keys=a&var_keys=b），Edge 只会保留最后一个。
            pairs = [(key, str(value)) for key, value in query.items() if value is not None]
            if pairs:
                url += "?" + urlencode(pairs)
        return url

    def request(self, method: str, path: str, *, query: dict[str, Any] | None = None,
                body: Any = None, quiet: bool = False) -> Any:
        url = self._url(path, query)
        data = None
        if body is not None:
            data = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        headers = {"Accept": "application/json"}
        if self.token:
            headers["Authorization"] = "Bearer " + self.token
        if data is not None:
            headers["Content-Type"] = "application/json; charset=utf-8"
        request = Request(url, data=data, headers=headers, method=method)
        if not quiet:
            print(f"-> {method} {url}")
            if body is not None:
                print("   " + json.dumps(body, ensure_ascii=False, separators=(",", ":")))
        try:
            with urlopen(request, timeout=self.timeout, context=self.ssl_context) as response:
                raw = response.read()
                status = response.status
        except HTTPError as exc:
            try:
                raw = exc.read()
            except OSError:
                raw = b""
            payload = _decode_json(raw)
            raise ApiError(exc.code, _error_detail(payload, raw, exc.code), method, path, payload) from None
        except (URLError, TimeoutError, OSError) as exc:
            reason = getattr(exc, "reason", exc)
            raise GatewayError(f"无法连接 {self.base}: {reason}") from None
        payload = _decode_json(raw)
        if payload is None:
            if raw:
                raise GatewayError(f"{method} {path} 返回了非 JSON 响应（HTTP {status}）；请确认 base_url 指向 .../api/v1")
            payload = {}
        return payload

    def get(self, path: str, query: dict[str, Any] | None = None, *, quiet: bool = False) -> Any:
        return self.request("GET", path, query=query, quiet=quiet)

    def post(self, path: str, body: Any, *, quiet: bool = False) -> Any:
        return self.request("POST", path, body=body, quiet=quiet)

    def workspace(self) -> Any:
        return self.get("/workspace")


# ---------------------------------------------------------------------------
# 字段校验与公共信封（三个版本字段都在这里取，不要手写常量）
# ---------------------------------------------------------------------------


def require_int(value: Any, label: str) -> int:
    if type(value) is not int:  # bool 是 int 子类，必须拒绝
        raise GatewayError(f"{label} 必须是 int，实际是 {value!r}；请重新 GET /workspace，不要用字符串/浮点/猜测值")
    return value


def device_by_id(snapshot: dict, device_id: str) -> dict:
    devices = snapshot.get("devices")
    if not isinstance(devices, list):
        raise GatewayError("workspace.devices 缺失或不是数组")
    for item in devices:
        if isinstance(item, dict) and item.get("device_id") == device_id:
            return item
    available = [item.get("device_id") for item in devices if isinstance(item, dict)]
    raise GatewayError(f"设备 {device_id!r} 不在 workspace.devices；可用 device_id: {available}")


def pick_device(snapshot: dict, args: argparse.Namespace) -> dict:
    devices = snapshot.get("devices")
    if not isinstance(devices, list) or not devices:
        raise GatewayError("workspace.devices 为空；没有可操作的设备")
    wanted = args.device_id or snapshot.get("selected")
    if not wanted and len(devices) == 1 and isinstance(devices[0], dict):
        wanted = devices[0].get("device_id")
    if not wanted:
        raise GatewayError("workspace.selected 为空；请用 --device-id 或 SMARTCAR_DEVICE_ID 指定 devices[*].device_id")
    return device_by_id(snapshot, str(wanted))


def build_workspace_command(snapshot: dict, dev: dict, action: str, extra: dict[str, Any], *,
                            client_id: str, omit_selected_remote_route: bool = False) -> dict:
    """构造 POST /workspace 信封。

    base_revision      <- Host workspace.revision（永远是 Host 顶层；所有非临时动作必须相等）
    edge_revision      <- devices[remote].edge_revision（仅远端；Host 会转成 Edge 的 base_revision）
    base_groups_revision（在 groups_apply 的 extra 里）<- device_schemes[dev].groups_revision
    """
    device_id = dev.get("device_id")
    if not isinstance(device_id, str) or not device_id:
        raise GatewayError("device_id 缺失")
    remote = dev.get("source") == "remote"
    selected = snapshot.get("selected")
    default_route = bool(
        omit_selected_remote_route
        and action in {"scheme_create", "scheme_load"}
        and remote
        and selected == device_id
    )
    body: dict[str, Any] = {
        "workspace_id": "default",
        "client_id": client_id,
        "request_id": uuid.uuid4().hex,
        "base_revision": require_int(snapshot.get("revision"), "workspace.revision"),
    }
    if default_route:
        # F2 默认路由：仅 scheme_create/scheme_load，且 selected 正是该远端设备。
        # 省略 device_id 和 session_id，Host 会代理到该 Edge 并自动补 selected 当前会话；
        # edge_revision 仍必须由客户端显式提供。groups_apply 不参与默认路由。
        body["edge_revision"] = require_int(dev.get("edge_revision"), "devices[remote].edge_revision")
    else:
        body["device_id"] = device_id
        session_id = dev.get("session_id")
        if not isinstance(session_id, str) or not session_id:
            raise GatewayError(f"设备 {device_id!r} 缺少 session_id；请重新 GET /workspace")
        body["session_id"] = session_id
        if remote:
            body["edge_revision"] = require_int(dev.get("edge_revision"), "devices[remote].edge_revision")
    body["action"] = action
    for key, value in extra.items():
        if key in body:
            raise GatewayError(f"extra 不允许覆盖信封字段 {key!r}")
        body[key] = value
    return body


def is_version_conflict(detail: str) -> bool:
    return any(text in (detail or "") for text in VERSION_CONFLICT_DETAILS)


@dataclass
class Runtime:
    gw: Gateway
    args: argparse.Namespace
    client_id: str


def send_replayable(rt: Runtime, device_id: str, action: str,
                    extra_fn: Callable[[dict, dict], dict] | dict | None = None, *,
                    allow_selected_remote_route: bool = False) -> dict:
    """可重放的 scheme_*/groups_apply 专用 409 重试骨架。

    每次尝试都重新 GET /workspace 并重新生成 request_id；只对三个版本的 409 重试。
    422、方案重名、request_id 复用、控制权/会话切换等 409 一律不自动重试。
    """
    last_detail = ""
    for attempt in range(1, rt.args.max_attempts + 1):
        snapshot = rt.gw.workspace()
        dev = device_by_id(snapshot, device_id)
        if callable(extra_fn):
            extra = extra_fn(snapshot, dev)
        elif extra_fn:
            extra = dict(extra_fn)
        else:
            extra = {}
        body = build_workspace_command(
            snapshot, dev, action, extra, client_id=rt.client_id,
            omit_selected_remote_route=rt.args.remote_default_route and allow_selected_remote_route,
        )
        tokens = f"base_revision={body['base_revision']}"
        if "edge_revision" in body:
            tokens += f" edge_revision={body['edge_revision']}"
        if "base_groups_revision" in body:
            tokens += f" base_groups_revision={body['base_groups_revision']}"
        print(f"[{action}] 尝试 {attempt}/{rt.args.max_attempts}: {tokens}")
        try:
            return rt.gw.post("/workspace", body)
        except ApiError as exc:
            last_detail = exc.detail
            if exc.status == 409 and is_version_conflict(exc.detail) and attempt < rt.args.max_attempts:
                # 远端 409 的响应 snapshot 可能是 Host 缓存旧值：不要直接用它重发。
                print(f"[409] {exc.detail} -> 丢弃旧令牌/旧 snapshot；"
                      f"{rt.args.retry_delay:.2f}s 后重新 GET /workspace 重算并换新 request_id")
                time.sleep(max(0.0, rt.args.retry_delay))
                continue
            raise
    raise GatewayError(f"{action} 版本冲突重试 {rt.args.max_attempts} 次仍失败: {last_detail}")


# ---------------------------------------------------------------------------
# 输出辅助
# ---------------------------------------------------------------------------


def show_health(gw: Gateway, health: Any) -> dict:
    if not isinstance(health, dict):
        raise GatewayError("GET /health 响应不是 JSON 对象")
    if (health.get("service") != "smartcar-debug" or health.get("api_version") != 1
            or health.get("mcu_handshake") != "v2-direct"):
        raise GatewayError("网关不是兼容的 smartcar-debug / api_version=1 / v2-direct；请确认地址和部署版本")
    mode = health.get("mode")
    if mode not in {"host", "edge"}:
        raise GatewayError(f"未知网关 mode={mode!r}（期望 host/edge）")
    if health.get("version") != "1.0.0":
        print(f"[warn] health.version={health.get('version')!r}；本示例按 1.0.0 当前工作树编写，旧部署（含 0.4.3）请按实际响应兜底。")
    if mode == "edge":
        if gw.secure and health.get("paired") is not True:
            raise GatewayError(
                "直连 Edge 必须 HTTPS + Bearer，且 /health.paired == true。请检查 SMARTCAR_TOKEN 是否为原始 token"
                "（不是配置里的 SHA-256 摘要），HTTPS 证书是否受信任（私有 CA 用 SMARTCAR_CA_FILE/--ca-file）。"
            )
        if not gw.secure and health.get("paired") is not True:
            print("[warn] 当前是回环 HTTP Edge（仅本机 demo/dev）：未带 Bearer 时依赖 require_local 回退；"
                  "真实 Edge 必须 HTTPS + Bearer。")
    caps = health.get("capabilities") or []
    print(f"[health] mode={mode} version={health.get('version')} edge_id={health.get('edge_id')} "
          f"paired={health.get('paired')} demo={health.get('demo')} tls={health.get('tls')}")
    print(f"[health] capabilities({len(caps)}): {', '.join(str(x) for x in caps)}")
    print("[health] note: capabilities 只是 UI 提示位，不是权限/功能开关；固定 15 项（含 annotations，旧 0.4.3 无此能力）不含 history/mcp。")
    return health


def scheme_view(snapshot: dict, device_id: str) -> dict:
    return (snapshot.get("device_schemes") or {}).get(device_id) or {}


def show_workspace(snapshot: Any, *, title: str = "workspace") -> dict:
    if not isinstance(snapshot, dict) or snapshot.get("type") != "snapshot":
        raise GatewayError("GET /workspace 没返回 type=='snapshot'；旧部署或地址不对")
    missing = [key for key in ("revision", "selected", "schemes", "device_schemes", "devices", "groups_revision")
               if key not in snapshot]
    if missing:
        raise GatewayError(f"workspace 缺少字段 {missing}；不要进入编辑，先确认网关版本")
    print(f"[{title}] revision={snapshot.get('revision')} selected={snapshot.get('selected')!r} "
          f"active_scheme={snapshot.get('active_scheme')!r} groups_revision={snapshot.get('groups_revision')}")
    for dev in snapshot.get("devices") or []:
        if not isinstance(dev, dict):
            continue
        remote = dev.get("source") == "remote"
        edge = f" edge_revision={dev.get('edge_revision')}" if remote else ""
        print(f"  device {dev.get('device_id')}: source={dev.get('source')} online={dev.get('online')} "
              f"session_id={dev.get('session_id')} build_id={dev.get('build_id')} "
              f"min_period={dev.get('min_period')}{edge}")
    for key, view in (snapshot.get("device_schemes") or {}).items():
        if not isinstance(view, dict):
            continue
        names = view.get("names") or []
        shown = list(names[:6])
        suffix = "..." if len(names) > len(shown) else ""
        print(f"  device_schemes[{key}]: active={view.get('active')!r} active_id={view.get('active_id')} "
              f"groups_revision={view.get('groups_revision')} groups={len(view.get('groups') or [])} "
              f"names={shown}{suffix}")
    return snapshot


def show_demand(demand: Any) -> None:
    if not isinstance(demand, dict):
        raise GatewayError("GET /demand 响应不是 JSON 对象")
    variables = demand.get("variables") or {}
    print(f"[demand] device_id={demand.get('device_id')} build_id={demand.get('build_id')} "
          f"session_id={demand.get('session_id')} variables={len(variables)}")
    for key, item in list(variables.items())[:8]:
        if not isinstance(item, dict):
            continue
        consumers = []
        for consumer in item.get("consumers") or []:
            if isinstance(consumer, dict):
                consumers.append(f"{consumer.get('kind') or consumer.get('consumer')}@{consumer.get('period_ms')}ms")
        print(f"  {key} name={item.get('name')!r} effective_period_ms={item.get('effective_period_ms')} "
              f"requested_period_ms={item.get('requested_period_ms')} consumers={consumers}")
    if not variables:
        print("  (当前没有生效需求；检查活动方案/组/watch/波形，或先执行 --write-demo)")
    print("  note: 生效需求只看 /demand；watch 只是旧镜像，不能当需求真值。")


def show_latest(latest: Any, device_id: str) -> None:
    if not isinstance(latest, dict):
        raise GatewayError("GET /latest 响应不是 JSON 对象")
    item = latest.get(device_id)
    if not isinstance(item, dict):
        print(f"[latest] 目标 {device_id} 不在响应中（/latest 仅包含 online 设备）；当前 keys={list(latest)[:6]}")
        return
    values = item.get("values") or {}
    print(f"[latest] {device_id} session_id={item.get('session_id')} values={len(values)}")
    for key, value in list(values.items())[:5]:
        print(f"  {key} = {_short(value)}")
    if not values:
        print("  (设备 online 但暂时没有样本：可能尚无生效需求或尚未采样)")
    print("  note: /latest 没有变量级时间戳；devices[*].last_sample_age_ms 是设备级新鲜度。")


def show_flash(flash: Any) -> None:
    if not isinstance(flash, dict):
        raise GatewayError("GET /flash 响应不是 JSON 对象")
    records = flash.get("records") or []
    source = " source=edge" if flash.get("source") == "edge" else ""
    print(f"[flash] device_id={flash.get('device_id')} build_id={flash.get('build_id')} "
          f"boot_id={flash.get('boot_id')} supported={flash.get('supported')} records={len(records)}{source}")
    for record in records[:5]:
        if isinstance(record, dict):
            picked = {key: record.get(key) for key in
                      ("name", "var_key", "value", "current_value", "result", "state", "confirmed_at") if key in record}
            print("  " + json.dumps(picked, ensure_ascii=False))
    print("  note: GET /flash 只读网关账本，不是 MCU Flash 内容清单；state 只有 verified_this_boot / last_confirmed，"
          "都不是“本次上电从车端读回核验”。本示例没有任何 Flash 写/擦除/恢复调用。")


def history_var_keys(snapshot: dict, device_id: str, session: dict) -> list[str]:
    env_keys = os.environ.get("SMARTCAR_HISTORY_VAR_KEYS", "").strip()
    if env_keys:
        return [key.strip() for key in env_keys.split(",") if key.strip()][:32]
    keys: list[str] = []
    variables = session.get("variables")
    if isinstance(variables, list):
        for item in variables:
            if (isinstance(item, dict) and isinstance(item.get("key"), str) and item["key"]
                    and item["key"] not in keys):
                keys.append(item["key"])
                if len(keys) >= 2:
                    return keys
    if keys:
        return keys
    # 旧会话元数据可能没有 variables；退回到当前设备视图里已启用的组 key。
    view = scheme_view(snapshot, device_id)
    for group in view.get("groups") or []:
        if isinstance(group, dict) and group.get("enabled", True):
            for key in group.get("variables") or {}:
                if isinstance(key, str) and key and key not in keys:
                    keys.append(key)
                    if len(keys) >= 2:
                        return keys
    return keys


def show_history(gw: Gateway, snapshot: dict, device_id: str) -> None:
    params = {"device_id": device_id, "page": 1, "page_size": 5, "order": "desc"}
    try:
        page = gw.get("/history/sessions", params)
    except ApiError as exc:
        if exc.status in (404, 405):
            print(f"[history] 路由不可用/未接线（HTTP {exc.status}: {_short(exc.detail)}）；旧部署先探测再显示历史页，"
                  "不要当成空历史。")
            return
        raise
    if not isinstance(page, dict) or not all(key in page for key in
                                             ("sessions", "total", "page", "page_size", "has_more")):
        print("[history] 响应缺少 sessions/total/page/page_size/has_more；按旧部署处理，不进入历史查询。")
        return
    sessions = page.get("sessions") or []
    print(f"[history] sessions total={page.get('total')} page={page.get('page')} "
          f"page_size={page.get('page_size')} has_more={page.get('has_more')}")
    if not sessions:
        print("[history] 200 空结果：暂无录制会话（空库/无匹配是 200，不是错误）；跳过 samples。")
        return
    session = sessions[0] if isinstance(sessions[0], dict) else {}
    session_id = session.get("session_id")
    if not isinstance(session_id, str) or not session_id:
        print("[history] 会话缺少 session_id；跳过 samples。")
        return
    print(f"[history] 最新会话 session_id={session_id} status={session.get('status')} "
          f"samples={session.get('samples')} segments={session.get('segment_count')} "
          f"duration_ms={session.get('duration_ms')} origin={session.get('origin')}")
    keys = history_var_keys(snapshot, device_id, session)
    sample_params: dict[str, Any] = {
        "device_id": device_id, "session_id": session_id, "page": 1, "page_size": 200,
        "order": "asc", "max_points": 300,
    }
    if keys:
        # 重点：多值参数是一个逗号字符串（不是列表/重复 query key）。
        sample_params["var_keys"] = ",".join(keys)
        print(f"[history] samples 的 var_keys={sample_params['var_keys']!r}（单个逗号字符串；不是重复 query key）")
    else:
        print("[history] 会话无 variables 元数据且未设置 SMARTCAR_HISTORY_VAR_KEYS；samples 不按变量过滤，仅用 max_points 限流。")
    try:
        samples = gw.get("/history/samples", sample_params)
    except ApiError as exc:
        if exc.status == 404:
            print(f"[history] samples 404：未知会话（可能刚被清理）{_short(exc.detail)}；不重试。")
            return
        if exc.status == 422:
            print(f"[history] samples 422：查询参数非法 {_short(exc.detail)}；不自动重试。")
            return
        raise
    if not isinstance(samples, dict):
        raise GatewayError("GET /history/samples 响应不是 JSON 对象")
    print(f"[history] samples total={samples.get('total')} raw_total={samples.get('raw_total')} "
          f"page={samples.get('page')} page_size={samples.get('page_size')} has_more={samples.get('has_more')} "
          f"downsampled={samples.get('downsampled')} time_estimated={samples.get('time_estimated')} "
          f"gap_count={samples.get('gap_count')} gaps_truncated={samples.get('gaps_truncated')}")
    for row in (samples.get("samples") or [])[:3]:
        if isinstance(row, dict):
            picked = {key: row.get(key) for key in
                      ("session_id", "var_key", "name", "source_us", "time_ms", "value",
                       "downsampled", "role", "time_estimated") if key in row}
            print("  " + json.dumps(picked, ensure_ascii=False))
    print("  note: source_us 是 MCU 单调时间；time_ms 是估算墙钟。time_estimated=true 时不要用 time_ms 做跨查询精确对比；"
          "max_points 是每个变量序列上限。")


def probe_history_errors(gw: Gateway) -> None:
    """两个只读探针，演示 History 404 与 422 的分支；均不重试。"""
    print("[history] 错误语义探针（只读；有意触发 404/422）：")
    missing = "codex-missing-" + uuid.uuid4().hex[:12]
    try:
        gw.get("/history/sessions/" + quote(missing, safe=""))
    except ApiError as exc:
        label = "OK" if exc.status == 404 else "WARN"
        print(f"  [{label}] 未知 session -> HTTP {exc.status}: {_short(exc.detail)}"
              + ("（期望 404；旧部署若路由缺失也可能 404）" if exc.status == 404 else "（1.0.0 未知 session 期望 404）"))
    else:
        print("  [WARN] 未知 session 返回 200；与 1.0.0 契约不符（旧部署？），History 可用性需另行探测。")
    try:
        gw.get("/history/sessions", {"page": 0})
    except ApiError as exc:
        label = "OK" if exc.status == 422 else "WARN"
        print(f"  [{label}] page=0 -> HTTP {exc.status}: {_short(exc.detail)}"
              + ("（期望 422；参数非法，不自动重试）" if exc.status == 422 else "（1.0.0 参数非法期望 422）"))
    else:
        print("  [WARN] page=0 返回 200；与 1.0.0 契约不符（旧部署？）。")
    print("  note: 500 是内部错误，不能伪装成 422；远端经 Host 代理时保留 Edge 的 404/422/5xx；仅网络/超时 -> 409。")


def print_api_error(exc: ApiError) -> None:
    print(f"\n[error] HTTP {exc.status} {exc.method} {exc.path}: {exc.detail}", file=sys.stderr)
    detail = exc.detail or ""
    hints: list[str] = []
    if exc.status == 409:
        if is_version_conflict(detail):
            hints.append("版本冲突：重新 GET /workspace，重算 base_revision / edge_revision / base_groups_revision；"
                         "远端还要等 Host 轮询刷新（约 350-500 ms，本示例 --retry-delay 默认 0.5s）。")
        elif "方案已存在" in detail or "方案名已存在" in detail:
            hints.append("方案名已存在：换一个 --scheme-name/SMARTCAR_DEMO_SCHEME；本示例不会覆盖已有方案。")
        elif "请求 ID" in detail:
            hints.append("request_id 已被另一个操作使用：每个逻辑动作/每次重试都生成新 request_id。")
        else:
            hints.append("409 不一定是版本冲突（也可能是会话/控制权/远端不可达等）；不要自动重试，先 GET /workspace 查看状态。")
    elif exc.status == 422:
        hints.append("422 是参数/业务校验错误，不自动重试；按 detail 修正输入或状态。")
        if exc.path.rstrip("/") == "/workspace":
            hints.append("若这是旧部署远端 workspace 把 Edge 409 降成 422，且 detail 含“版本已更新/请求 ID/控制权/已存在/会话”，"
                         "请按冲突流程 GET /workspace 后重试一次（当前 1.0.0 工作树会保留 409）。")
    elif exc.status == 404:
        hints.append("404：设备/方案/会话/路由不存在；刷新 workspace，或确认网关是否已接线该路由。")
    elif exc.status == 403:
        hints.append("403：检查 HTTPS + Bearer、Origin/角色限制（例如 Edge 只允许本机 Host 做 VOFA，Host 本机不能录制）。")
    elif exc.status >= 500:
        hints.append("5xx：网关内部或代理错误；History 的 500 不应被当成 422 或空结果。")
    for hint in hints:
        print("  hint: " + hint, file=sys.stderr)


# ---------------------------------------------------------------------------
# 只读、写演示、录制、重连
# ---------------------------------------------------------------------------


def run_read_only(rt: Runtime, health: dict) -> int:
    gw = rt.gw
    snapshot = show_workspace(gw.workspace())
    try:
        dev = pick_device(snapshot, rt.args)
    except GatewayError as exc:
        print(f"[skip] 没有可用目标设备，跳过 demand/latest/flash/history 探测：{exc}")
        return 0
    device_id = dev["device_id"]
    print(f"[target] device_id={device_id} source={dev.get('source')} online={dev.get('online')} "
          f"min_period={dev.get('min_period')}")

    show_demand(gw.get("/demand", {"device_id": device_id}))
    show_latest(gw.get("/latest"), device_id)
    show_flash(gw.get("/flash", {"device_id": device_id}))
    show_history(gw, snapshot, device_id)
    if not rt.args.skip_history_error_probes:
        probe_history_errors(gw)
    print("[done] 只读探测完成：未发送 POST，未写参数，未触碰 Flash 写接口。")
    return 0


def derive_demo_groups(gw: Gateway, snapshot: dict, dev: dict) -> tuple[list[dict], str]:
    """为写演示生成 groups（单个示例组）。优先级：显式 env > 当前启用组 > 活动索引前 2 个可读变量。"""
    device_id = dev["device_id"]
    view = scheme_view(snapshot, device_id)
    min_period = dev.get("min_period")
    min_period = max(1, min_period if type(min_period) is int else 1)
    periods: dict[str, int] = {}
    source = ""

    env_keys = os.environ.get("SMARTCAR_DEMO_KEYS", "").strip()
    if env_keys:
        keys = [key.strip() for key in env_keys.split(",") if key.strip()]
        if not keys or len(keys) > 32:
            raise GatewayError("SMARTCAR_DEMO_KEYS 必须是 1-32 个逗号分隔的 32 位小写 hex 变量 key")
        for key in keys:
            if not HEX32.fullmatch(key):
                raise GatewayError(f"SMARTCAR_DEMO_KEYS 里的 key 不是 32 位小写 hex：{key!r}")
        raw_period = os.environ.get("SMARTCAR_DEMO_PERIOD_MS", "100").strip()
        try:
            period = int(raw_period)
        except ValueError:
            raise GatewayError("SMARTCAR_DEMO_PERIOD_MS 必须是整数毫秒") from None
        if not 1 <= period <= 65535:
            raise GatewayError("SMARTCAR_DEMO_PERIOD_MS 须在 1-65535 之间")
        periods = {key: max(min_period, period) for key in dict.fromkeys(keys)}
        source = "SMARTCAR_DEMO_KEYS"
    else:
        for group in view.get("groups") or []:
            if not isinstance(group, dict) or not group.get("enabled", True):
                continue
            for key, period in (group.get("variables") or {}).items():
                if isinstance(key, str) and key and type(period) is int and 1 <= period <= 65535:
                    periods[key] = min(periods.get(key, period), period)
        if periods:
            source = "device_schemes[dev].groups（当前 build 的启用组；不直接信任旧 watch 镜像）"
        else:
            digest = dev.get("active_index")
            if isinstance(digest, str) and digest:
                try:
                    index = gw.get("/indexes/" + quote(digest, safe=""))
                except ApiError as exc:
                    if exc.status != 404:
                        raise
                    index = None
                if isinstance(index, dict):
                    for item in index.get("variables") or []:
                        if not isinstance(item, dict):
                            continue
                        key = item.get("key")
                        if (isinstance(key, str) and key and item.get("readable", True) is not False
                                and key not in periods):
                            periods[key] = max(min_period, 100)
                            if len(periods) >= 2:
                                break
                    if periods:
                        source = "当前 active_index 的前 2 个可读变量（回退）"

    if not periods:
        return [], "none"
    if len(periods) > 32:
        print(f"[warn] 找到 {len(periods)} 个变量，groups.variables 上限 32，只取前 32 个")
        periods = dict(list(periods.items())[:32])
    cleaned = {key: min(65535, max(min_period, int(period))) for key, period in periods.items()}
    group = {
        "id": "grp_codex_demo",
        "name": "Codex 示例组",
        "enabled": True,
        "variables": cleaned,
        "log_sites": [],
    }
    return [group], source


def run_write_demo(rt: Runtime, health: dict) -> int:
    gw = rt.gw
    args = rt.args
    snapshot = show_workspace(gw.workspace())
    dev = pick_device(snapshot, args)
    device_id = dev["device_id"]
    if not dev.get("online"):
        raise GatewayError(f"目标设备 {device_id} 离线；写演示需要在线设备才能让 groups_apply 重配并回读 demand。可先跑 --read-only。")
    if args.remote_default_route:
        if dev.get("source") == "remote" and snapshot.get("selected") == device_id:
            print("[route] --remote-default-route 生效：scheme_create/scheme_load 将省略 device_id/session_id，"
                  "由 Host 默认路由到 selected 远端；edge_revision 仍显式带；groups_apply 仍显式带齐。")
        else:
            print("[route] --remote-default-route 仅对 selected 远端设备的 scheme_create/scheme_load 生效；"
                  "当前目标不满足，仍显式带 device_id/session_id/edge_revision。")

    scheme = (args.scheme_name or (
        "Codex示例-" + datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:4]
    )).strip()
    if not 1 <= len(scheme) <= 64:
        raise GatewayError("方案名须为 1-64 个字符（--scheme-name / SMARTCAR_DEMO_SCHEME）")
    groups, source = derive_demo_groups(gw, snapshot, dev)
    variable_count = sum(len(group.get("variables") or {}) for group in groups)
    print(f"[write-demo] target={device_id} scheme={scheme!r} groups_source={source} variables={variable_count}")
    if not groups:
        print("[warn] 没有可派生的变量，将用 groups:[] 演示 groups_apply（不会产生新需求，record_start 会因无需求 422）；"
              "可用 SMARTCAR_DEMO_KEYS 指定 32 位 hex key。")
    print("[write-demo] 将新建独立方案并切换活动方案（不覆盖已有方案）；groups_apply 是整组替换目标当前 build 的组。")

    answer = send_replayable(rt, device_id, "scheme_create", {"name": scheme}, allow_selected_remote_route=True)
    print(f"[scheme_create] 200；方案已创建但尚未激活。当前侧方案: "
          f"{list((answer.get('schemes') or {}).keys()) if dev.get('source') != 'remote' else scheme_view(answer, device_id).get('names')}")

    answer = send_replayable(rt, device_id, "scheme_load", {"name": scheme}, allow_selected_remote_route=True)
    active = scheme_view(answer, device_id).get("active")
    print(f"[scheme_load] 200；目标侧 active_scheme={active!r}（本地看顶层 active_scheme，远端看 device_schemes[dev].active）")

    def groups_extra(current: dict, current_dev: dict) -> dict:
        # 每次尝试都从最新快照取设备视图的 groups_revision；远端设备绝对不能取顶层 workspace.groups_revision。
        view = scheme_view(current, current_dev["device_id"])
        return {
            "scheme": scheme,
            "base_groups_revision": require_int(view.get("groups_revision"), "device_schemes[dev].groups_revision"),
            "groups": groups,
        }

    answer = send_replayable(rt, device_id, "groups_apply", groups_extra, allow_selected_remote_route=False)
    view = scheme_view(answer, device_id)
    print(f"[groups_apply] 200；device_schemes[{device_id}].groups_revision={view.get('groups_revision')} "
          f"groups={len(view.get('groups') or [])}；workspace.groups_revision={answer.get('groups_revision')}")
    if dev.get("source") == "remote":
        print("  note: 远端设备必须取 device_schemes[dev].groups_revision（Edge 计数）；顶层 workspace.groups_revision 是 Host 本地计数。")

    after = show_workspace(gw.workspace(), title="workspace(after)")
    show_demand(gw.get("/demand", {"device_id": device_id}))
    deadline = time.monotonic() + 3.0
    latest: Any = {}
    while True:
        latest = gw.get("/latest", quiet=True)
        if (isinstance(latest, dict) and isinstance(latest.get(device_id), dict)
                and (latest[device_id].get("values") or {})):
            break
        if time.monotonic() >= deadline:
            break
        time.sleep(0.2)
    show_latest(latest, device_id)
    print(f"[done] 写演示完成；新方案 {scheme!r} 现在是目标侧活动方案（不会自动删除/恢复旧方案）。"
          "要录制请另跑 --record-demo --allow-write；要查看历史请跑 --read-only。")
    return 0


def summarize_recorder(state: Any) -> str:
    if not isinstance(state, dict):
        return _short(state)
    keys = ("active", "device_id", "session_id", "segments", "samples", "dropped", "reason", "origin",
            "indexed", "history_error", "state", "paused", "retry_at", "last_error")
    return json.dumps({key: state.get(key) for key in keys if key in state}, ensure_ascii=False)


def stop_recording(rt: Runtime, device_id: str) -> dict:
    """record_stop 是幂等收尾：用最新 workspace 重算令牌；仅对版本 409 刷新后重试。"""
    last_error: ApiError | None = None
    for attempt in range(1, rt.args.max_attempts + 1):
        snapshot = rt.gw.workspace()
        dev = device_by_id(snapshot, device_id)
        body = build_workspace_command(snapshot, dev, "record_stop", {}, client_id=rt.client_id)
        print(f"[record_stop] 尝试 {attempt}/{rt.args.max_attempts}: base_revision={body['base_revision']}"
              + (f" edge_revision={body['edge_revision']}" if "edge_revision" in body else ""))
        try:
            answer = rt.gw.post("/workspace", body)
            return answer if isinstance(answer, dict) else {}
        except ApiError as exc:
            last_error = exc
            if exc.status == 409 and is_version_conflict(exc.detail) and attempt < rt.args.max_attempts:
                print(f"[record_stop 409] {exc.detail} -> 刷新 workspace 后重试停止（停止是幂等收尾，避免录制悬空）")
                time.sleep(max(0.0, rt.args.retry_delay))
                continue
            raise
    raise GatewayError(f"record_stop 重试 {rt.args.max_attempts} 次仍失败: {last_error}")


def wait_history_session(rt: Runtime, device_id: str, session_id: str, *, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    last: dict | None = None
    while time.monotonic() < deadline:
        try:
            page = rt.gw.get("/history/sessions",
                             {"device_id": device_id, "session_id": session_id, "page": 1, "page_size": 1},
                             quiet=True)
        except ApiError as exc:
            if exc.status in (404, 405):
                print(f"[history] 录后查询暂不可用/未接线（HTTP {exc.status}）；稍后用 --read-only 查看。")
                return
            raise
        rows = page.get("sessions") if isinstance(page, dict) else None
        if rows and isinstance(rows[0], dict):
            last = rows[0]
            if last.get("status") != "recording":
                break
        time.sleep(0.25)
    if last:
        print(f"[history] session_id={last.get('session_id')} status={last.get('status')} "
              f"samples={last.get('samples')} segments={last.get('segment_count')} "
              f"duration_ms={last.get('duration_ms')}")
    else:
        print(f"[history] 暂未查到会话 {session_id}（可能仍在落盘/索引）；稍后运行 --read-only 查看。")


def run_record_demo(rt: Runtime, health: dict) -> int:
    gw = rt.gw
    args = rt.args
    snapshot = show_workspace(gw.workspace())
    dev = pick_device(snapshot, args)
    device_id = dev["device_id"]
    mode = health.get("mode")
    if mode != "edge" and dev.get("source") != "remote":
        print("[skip] Host + 本地设备：1.0.0 的 record_start/record_stop 只在数据源所属 Edge 执行，"
              "Host 本机（含 demo-a）会返回 422“录制只能在数据源所属的 Edge 操作”。未发送任何请求。")
        print("       请直连 Edge（--base-url https://... 并带 token），或把 --device-id 指向 Host 上 source=='remote' 的车辆。")
        return 0
    if not dev.get("online"):
        raise GatewayError(f"目标设备 {device_id} 离线，无法录制")
    if not 0.5 <= args.record_seconds <= 10.0:
        raise GatewayError("--record-seconds 须在 0.5-10 之间（示例不会长时间占用设备）")
    demand = gw.get("/demand", {"device_id": device_id})
    show_demand(demand)
    if not (demand.get("variables") or {}):
        raise GatewayError("当前 /demand.variables 为空：record_start 会 422（如“先选择需要记录的 Watch 或波形”）。"
                           "请先配置组/监看或运行 --write-demo，再重试。")
    print(f"[record] 目标 {device_id}（mode={mode}, source={dev.get('source')}）将开始录制约 "
          f"{args.record_seconds:.1f}s，然后停止；录制产生在 Edge，历史在 Edge。")

    # record_start：有副作用，不套用自动重试；用最新快照只发一次。
    snapshot = gw.workspace()
    dev = device_by_id(snapshot, device_id)
    start_body = build_workspace_command(snapshot, dev, "record_start", {}, client_id=rt.client_id)
    try:
        started = gw.post("/workspace", start_body)
    except ApiError as exc:
        if exc.status == 409:
            print("[record_start] 409：不自动重试录制开始（有副作用）；先重新 GET /workspace 并读取 recording 状态，"
                  "确认未开始后再决定是否重跑。", file=sys.stderr)
        raise
    print("[record_start] 返回 recorder.state()（不是 snapshot，不递增 revision）: " + summarize_recorder(started))
    interrupted = False
    try:
        time.sleep(args.record_seconds)
    except KeyboardInterrupt:
        interrupted = True
        print("\n[record] 收到中断，停止录制...")
    finally:
        # 只要 record_start 成功过，就必须尽力收尾；stop 失败会向上抛出（非零退出）。
        final_state = stop_recording(rt, device_id)
        print("[record_stop] 返回 recorder.state(): " + summarize_recorder(final_state))
    if interrupted:
        return 130
    session_id = final_state.get("session_id") or (started.get("session_id") if isinstance(started, dict) else None)
    if isinstance(session_id, str) and session_id:
        wait_history_session(rt, device_id, session_id)
    print("[done] 录制演示完成。历史明细：python quickstart.py --read-only（sessions/samples）；"
          "若 stop 返回 409，重读 /workspace.recording 后用最新快照补发 record_stop，勿反复 record_start。")
    return 0


def run_reconnect(rt: Runtime, health: dict) -> int:
    gw = rt.gw
    snapshot = show_workspace(gw.workspace())
    dev = pick_device(snapshot, rt.args)
    device_id = dev["device_id"]
    print(f"[reconnect] 目标 {device_id}（source={dev.get('source')}, online={dev.get('online')}）；"
          "重连会重建会话/订阅，不回放未确认写；可能短暂中断采样。")
    body = {"session_id": dev.get("session_id")}
    answer = gw.post("/devices/" + quote(device_id, safe="") + "/reconnect", body)
    if not isinstance(answer, dict):
        raise GatewayError("重连响应不是 JSON 对象")
    picked = {key: answer.get(key) for key in
              ("device_id", "state", "paused", "retry_at", "last_error") if key in answer}
    print("[reconnect] " + json.dumps(picked, ensure_ascii=False))
    handshake = answer.get("handshake") if isinstance(answer.get("handshake"), dict) else {}
    print("[reconnect] handshake: " + json.dumps(
        {key: handshake.get(key) for key in
         ("protocol", "build_id", "slots", "min_period", "param_flash", "image", "transport") if key in handshake},
        ensure_ascii=False))
    new_snapshot = answer.get("snapshot")
    if isinstance(new_snapshot, dict):
        print(f"[reconnect] snapshot.revision={new_snapshot.get('revision')}；后续请求请用新 snapshot 或重新 GET /workspace。")
    print("[reconnect] 注意：409 可能表示远端/会话切换或 Edge 不可达，不是版本冲突重试场景；"
          "重新 GET /workspace 读取 state/paused/retry_at/last_error，勿循环暴力重连。")
    return 0


# ---------------------------------------------------------------------------
# dry-run 计划（不联网）
# ---------------------------------------------------------------------------


def _plan_body(client_id: str, action: str, extra: dict[str, Any], *, default_route: bool = False) -> dict:
    body: dict[str, Any] = {
        "workspace_id": "default",
        "client_id": client_id,
        "request_id": "<new uuid4 hex / 每个逻辑动作与每次重试都换新>",
        "base_revision": "<workspace.revision: int>",
    }
    if default_route:
        body["edge_revision"] = "<devices[target].edge_revision: int；远端默认路由仍必须显式带>"
    else:
        body["device_id"] = "<devices[target].device_id: Host key，不是 Edge 内部 id>"
        body["session_id"] = "<devices[target].session_id>"
        body["edge_revision"] = "<仅 source=='remote' 时带 devices[target].edge_revision: int；本地省略>"
    body["action"] = action
    body.update(extra)
    return body


def _print_request(method: str, url: str, body: dict | None = None) -> None:
    print(f"{method} {url}")
    if body is not None:
        print(json.dumps(body, ensure_ascii=False, indent=2))


def print_plan(args: argparse.Namespace, action: str | None) -> None:
    base = args.base_url.rstrip("/")
    client_id = (os.environ.get("SMARTCAR_CLIENT_ID") or DEFAULT_CLIENT_ID).strip() or DEFAULT_CLIENT_ID
    device = args.device_id or "<device_id: env/--device-id 或 workspace.selected>"
    scheme = (args.scheme_name or "Codex示例-<UTC时间戳>-<4hex>").strip()
    default_route = bool(args.remote_default_route)
    want_all = action is None
    print("=" * 86)
    print("SmartCarDebug 1.0.0 - Codex HTTP quickstart | DRY-RUN（不联网，不发送任何请求）")
    print(f"base_url : {base}")
    print(f"client_id: {client_id}   （进程内固定；request_id 每个逻辑动作新生成）")
    print(f"target   : {device}")
    print("变量占位符 <...> 应在运行时从 GET /workspace 或响应取值；token 只来自 SMARTCAR_TOKEN，不写进命令/文件。")
    print("=" * 86)

    if want_all or action == "read-only":
        print("\n--- 1. 只读探测（--read-only；全部 GET，不发 POST） ---")
        print(f"GET  {base}/health")
        print("     -> 核对 service=='smartcar-debug'、api_version==1、mcu_handshake=='v2-direct'、mode∈{host,edge}；"
              "直连 Edge 还要 paired==true")
        print(f"GET  {base}/workspace")
        print(f"GET  {base}/demand?device_id={device}")
        print(f"GET  {base}/latest")
        print(f"GET  {base}/flash?device_id={device}                  # 只读账本；没有 Flash 写/擦除/恢复")
        print(f"GET  {base}/history/sessions?device_id={device}&page=1&page_size=5&order=desc")
        print(f"GET  {base}/history/samples?device_id={device}&session_id=<session_id>"
              "&var_keys=<key1>,<key2>&max_points=300&order=asc&page=1&page_size=200")
        print("     注: var_keys 是单个逗号字符串（URL 编码后可为 %2C）；不要写成 var_keys=k1&var_keys=k2；"
              "max_points 是每个变量序列上限。")
        print("错误语义探针（--skip-history-error-probes 可跳过；均为只读 GET）:")
        print(f"GET  {base}/history/sessions/codex-missing-<uuid>    -> 期望 404（未知 session；旧部署路由缺失也可能 404）")
        print(f"GET  {base}/history/sessions?page=0                   -> 期望 422（参数非法，不自动重试）")
        print("     404/422/500 按实际状态码分支；远端经 Host 代理时保留 Edge 的 404/422/5xx；仅网络/超时 -> 409。")

    if want_all or action == "write-demo":
        print("\n--- 2. 写演示（--write-demo --allow-write；真实执行前必须显式授权） ---")
        print("说明: 只在目标侧新建独立方案（不覆盖已有方案），随后 scheme_load 切为活动方案并 groups_apply；"
              "不会删除/恢复旧方案。")
        if default_route:
            print("路由: 已加 --remote-default-route -> 仅当 selected==目标且 source=='remote' 时，"
                  "scheme_create/scheme_load 省略 device_id/session_id；edge_revision 仍显式；groups_apply 仍显式带齐。")
        else:
            print("路由: 默认始终显式带 device_id + session_id + edge_revision；"
                  "加 --remote-default-route 可演示 F2：selected 远端时 scheme_* 省略 device_id/session_id（仍必带 edge_revision）。")
        create_body = _plan_body(client_id, "scheme_create", {"name": scheme}, default_route=default_route)
        print("[1/3] 新建方案（不激活；重名 409）：")
        _print_request("POST", f"{base}/workspace", create_body)
        load_body = _plan_body(client_id, "scheme_load", {"name": scheme}, default_route=default_route)
        print("[2/3] 加载方案（变为 active；把该方案 watch/plots/favorites 应用到顶层并按需求重配在线设备）：")
        _print_request("POST", f"{base}/workspace", load_body)
        groups_extra = {
            "scheme": scheme,
            "base_groups_revision": "<device_schemes[target].groups_revision: int；远端必须是 Edge 计数，"
                                    "不能用 workspace.groups_revision>",
            "groups": [{
                "id": "grp_codex_demo",
                "name": "Codex 示例组",
                "enabled": True,
                "variables": {"<32位稳定 hex 变量 key>": 100},
                "log_sites": [],
            }],
        }
        group_body = _plan_body(client_id, "groups_apply", groups_extra, default_route=False)
        print("[3/3] 整组替换目标当前 build 的组（列表顺序即 order；[] 清空；≤32 组；变量周期 >= 设备 min_period）：")
        _print_request("POST", f"{base}/workspace", group_body)
        print("     实际执行取变量优先级: SMARTCAR_DEMO_KEYS（显式）> 当前启用组 > 活动索引前 2 个可读变量；"
              "都没有则发送 groups:[]。")
        print("     成功后回读 GET /demand?device_id=... 与 GET /latest；409 只对三个版本冲突重试（重新 GET /workspace + 新 request_id）。")

    if want_all or action == "record-demo":
        print("\n--- 3. 录制演示（--record-demo --allow-write；仅 Edge 或 Host 上的 remote 设备） ---")
        print("Host + 本地设备（含 demo-a）会 422“录制只能在数据源所属的 Edge 操作”，示例直接跳过、不发请求。")
        print("录制只在 Edge 执行；Host 代理 source=='remote' 的设备。前提：设备 online、索引/固件就绪、/demand 非空。")
        record_extra = {}
        print("[1/3] record_start（成功返回 recorder.state()，不是 snapshot，不递增 revision；有副作用，不自动重试 409）：")
        _print_request("POST", f"{base}/workspace", _plan_body(client_id, "record_start", record_extra))
        print(f"[2/3] 等待 --record-seconds（默认 2.0s；示例限制 0.5-10s）")
        print("[3/3] record_stop（finally 中尽力发送；用最新 workspace 重算令牌；停止是幂等收尾，409 版本冲突会刷新后重试）：")
        _print_request("POST", f"{base}/workspace", _plan_body(client_id, "record_stop", record_extra))
        print("     停后轮询 GET /history/sessions?device_id=...&session_id=... 等状态落定；完整历史用 --read-only。")

    if want_all or action == "reconnect":
        print("\n--- 4. 重连（--reconnect --allow-write）与 Flash 只读 ---")
        print("重连会重建设备会话/订阅，可能短暂中断采样；不回放未确认写。")
        _print_request("POST", f"{base}/devices/<device_id>/reconnect",
                       {"session_id": "<devices[target].session_id；可省/空，但显式带最安全>"})
        print("     404 未知设备；Host 本地 422（无已知路径/端口消失/不唯一）；Edge 422（demo 或未配置托管串口）；"
              "远端/Edge 会话切换或不可达 409。均不自动重试。")
        print(f"GET  {base}/flash?device_id={device}    # 仅只读账本；本示例没有 Flash 写/擦除/恢复接口调用。")

    print("\n--- 安全边界与执行方式 ---")
    print("* 本示例不发送 action=='write'（写参数），也没有任何 Flash 写/擦除/恢复调用；/flash 只读。")
    print("* --write-demo / --record-demo / --reconnect 在未加 --allow-write 时会直接拒绝，不发送任何请求。")
    if want_all:
        print("建议依次执行（每条都是独立命令；dry-run 默认不会联网）：")
        print("  1) python examples/codex-api/quickstart.py --read-only")
        print("  2) python examples/codex-api/quickstart.py --write-demo --allow-write")
        print("  3) python examples/codex-api/quickstart.py --record-demo --allow-write   # 仅 Edge/remote")
        print("  4) python examples/codex-api/quickstart.py --reconnect --allow-write")
    elif action is not None:
        print(f"预览指定了 --{action}；实际执行请确认目标与影响后加 --allow-write（只读模式除外）。")
    if args.allow_write:
        print("注意: 本次带了 --allow-write，但当前是 dry-run，仍然不会发送任何请求。")
    print("=" * 86)


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------


def _force_utf8() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except (ValueError, OSError):
                pass


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="quickstart.py",
        description="SmartCarDebug 1.0.0 Codex HTTP 最小示例：默认 dry-run；只读仅 GET；真实写操作必须 --allow-write。",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=EPILOG,
    )
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--read-only", action="store_true",
                        help="只读探测：GET health/workspace/demand/latest/flash/history（不含写参数/Flash 写）")
    action.add_argument("--write-demo", action="store_true",
                        help="写演示：新建独立方案 -> scheme_load -> groups_apply；必须 --allow-write，执行前请确认目标")
    action.add_argument("--record-demo", action="store_true",
                        help="录制演示：record_start -> 等待 -> record_stop；必须 --allow-write；仅 Edge 或 Host remote 设备")
    action.add_argument("--reconnect", action="store_true",
                        help="重连目标设备 POST /devices/{id}/reconnect；必须 --allow-write；会重建会话")
    parser.add_argument("--dry-run", action="store_true",
                        help="不联网，打印请求计划；无动作参数时默认即 dry-run 全部（可与动作参数合用只预览该动作）")
    parser.add_argument("--allow-write", action="store_true",
                        help="显式授权真实状态变更（--write-demo/--record-demo/--reconnect）；缺少则直接拒绝、不联网")
    parser.add_argument("--remote-default-route", action="store_true",
                        help="仅写演示 scheme_create/scheme_load：selected 为远端时省略 device_id/session_id，演示 F2 默认路由；"
                             "edge_revision 仍必带，groups_apply 仍显式")
    parser.add_argument("--device-id", default=os.environ.get("SMARTCAR_DEVICE_ID") or None,
                        help="目标设备 key（Host devices[*].device_id）；默认 workspace.selected")
    parser.add_argument("--scheme-name", default=os.environ.get("SMARTCAR_DEMO_SCHEME") or None,
                        help="写演示新方案名；默认 Codex示例-<UTC时间戳>-<4hex>；不要用已有方案名")
    parser.add_argument("--record-seconds", type=float, default=2.0,
                        help="录制演示持续秒数（0.5-10，默认 2.0）")
    parser.add_argument("--retry-delay", type=float, default=0.5,
                        help="409 后等待秒数，给 Host 轮询 Edge 快照留时间（默认 0.5）")
    parser.add_argument("--max-attempts", type=int, default=3,
                        help="可重放 scheme/group 操作的最大尝试次数（默认 3）")
    parser.add_argument("--timeout", type=float, default=20.0, help="单个 HTTP 请求超时秒数（默认 20）")
    parser.add_argument("--ca-file", default=os.environ.get("SMARTCAR_CA_FILE") or None,
                        help="HTTPS 私有 CA 的 PEM 文件；不提供则使用系统信任库")
    parser.add_argument("--skip-history-error-probes", action="store_true",
                        help="只读模式跳过有意触发 404/422 的两个 History 探针")
    parser.add_argument("--base-url", default=os.environ.get("SMARTCAR_API") or DEFAULT_BASE,
                        help="网关 API 根地址，默认 http://127.0.0.1:8765/api/v1（也可用 SMARTCAR_API）")
    return parser.parse_args(argv)


def _action_of(args: argparse.Namespace) -> str | None:
    if args.read_only:
        return "read-only"
    if args.write_demo:
        return "write-demo"
    if args.record_demo:
        return "record-demo"
    if args.reconnect:
        return "reconnect"
    return None


def main(argv: list[str] | None = None) -> int:
    _force_utf8()
    args = parse_args(argv)
    action = _action_of(args)

    if args.dry_run or action is None:
        print_plan(args, action)
        return 0

    if action in {"write-demo", "record-demo", "reconnect"} and not args.allow_write:
        flag = {"write-demo": "--write-demo", "record-demo": "--record-demo", "reconnect": "--reconnect"}[action]
        print(f"[拒绝] {flag} 会改变网关/设备状态；确认目标与影响后显式加 --allow-write。未发送任何请求。", file=sys.stderr)
        print(f"        预览: python quickstart.py --dry-run {flag}", file=sys.stderr)
        return 2

    if not 1 <= args.max_attempts <= 5:
        print("[错误] --max-attempts 须在 1-5 之间", file=sys.stderr)
        return 2
    if not 0.0 <= args.retry_delay <= 5.0:
        print("[错误] --retry-delay 须在 0-5 秒之间", file=sys.stderr)
        return 2
    if args.timeout <= 0:
        print("[错误] --timeout 必须为正数", file=sys.stderr)
        return 2

    client_id = (os.environ.get("SMARTCAR_CLIENT_ID") or DEFAULT_CLIENT_ID).strip()
    if not 1 <= len(client_id) <= 100:
        print("[错误] SMARTCAR_CLIENT_ID 须为 1-100 字符", file=sys.stderr)
        return 2
    try:
        gw = Gateway(args.base_url, token=os.environ.get("SMARTCAR_TOKEN"), ca_file=args.ca_file, timeout=args.timeout)
    except ValueError as exc:
        print(f"[错误] {exc}", file=sys.stderr)
        return 2
    rt = Runtime(gw=gw, args=args, client_id=client_id)
    try:
        health = show_health(gw, gw.get("/health"))
        if action == "read-only":
            return run_read_only(rt, health)
        if action == "write-demo":
            print("[授权] 你已显式传入 --allow-write；本次会真实修改目标侧方案/组并切换活动方案。")
            return run_write_demo(rt, health)
        if action == "record-demo":
            print("[授权] 你已显式传入 --allow-write；本次会在数据源所属 Edge 上真实开始并停止一段录制。")
            return run_record_demo(rt, health)
        if action == "reconnect":
            print("[授权] 你已显式传入 --allow-write；本次会真实重连设备并重建会话。")
            return run_reconnect(rt, health)
        return 2
    except ApiError as exc:
        print_api_error(exc)
        return 1
    except GatewayError as exc:
        print(f"\n[error] {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\n[interrupted] 已中断；请用 --read-only 或 GET /workspace 核对设备/录制状态。", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
