# PC 端历史同步 / 归档设计

2026-12-16 ｜ SmartCarDebug-E18 ｜ 原型范围：`gateway/smartcar_debug/history_sync.py`、`tests/test_history_sync.py` ｜ **第三轮审计加固**：跳过前必须比对 manifest SHA-256；`include_samples` 默认 `False`

> **2026-12-16 方向调整：PC 实时镜像录制已取消 / 不实施，不作为当前路线。** 本文的 PC 历史同步 / 归档仍是当前 PC 路线的一部分（已实现并离线验证的只读归档库，配套独立 CLI 见 [PC同步CLI.md](PC同步CLI.md)；未接 app/前端/Codex/MCP，未真机验收）。**PC 端当前路线改为日志会话管理 + 归档 + Excel 导出**，新需求见 PC日志会话管理.md、[变量标注Excel导入导出.md](变量标注Excel导入导出.md)（由其他 Agent 落盘；未落盘/未集成前不要当作已有实现）；Edge 保留/自动清理见 [保留与归档策略设计.md](保留与归档策略设计.md)。下文保留原设计正文与历史口径，其中“实时镜像以后怎么做”等仅作取消前背景。

对应接口文档：[后端 P1 接口说明](后端-P1-接口说明.md)、[后端 P0 接口说明](后端-P0-接口说明.md)。
关联模块：[history.py](../gateway/smartcar_debug/history.py)、[recording.py](../gateway/smartcar_debug/recording.py)、[app.py](../gateway/smartcar_debug/app.py)、[remote.py](../gateway/smartcar_debug/remote.py)。

## 0. 结论与边界

| 问题 | 结论 |
| --- | --- |
| 录制放在 PC 是否更合适？ | **不替换现有 Edge 录制**。Edge 仍是录制的唯一权威：只有 Edge 能持续接收 MCU 实时样本、写入 MCAP、维护会话/事件索引并处理掉电残段。PC 位于局域网/桌面侧，适合做**历史归档、离线分析、长期保存和跨会话对比**。 |
| PC 端这次做什么？ | 新增可复用的只读客户端 `HistorySync`：直连 Edge，分页拉取 `/history/sessions`、`segments`、`events`（`samples` 仅在显式开启时），把 `/recordings/{filename}` 下载到本地归档目录；增量跳过前用 manifest 中首次归档的 SHA-256 复核本地字节（有服务端摘要时同时校验），无摘要不跳过；失败有限重试、`.part` 断点、临时文件 + 原子 rename。 |
| PC 端这次不做什么？ | **不实现实时镜像录制（2026-12-16 已决定取消 / 不实施，不作为当前路线）**，不新增样本流，不改 Edge 录制/调度，不接 `app.py` / `workbench.py` / 前端 / Codex / MCP；`history_sync.py` 本身不增加 CLI/UI（独立包装脚本 `tools/sync_history_to_pc.py` 另计，见 [PC同步CLI](PC同步CLI.md)），不触真实板子/串口/香橙派。 |
| 同步 `ok=true` 能否作为删除板端原件的依据？ | **不能**。`report.ok` / `manifest.complete` 只表示本次拉取/归档流程没有错误；当前真机 Edge 清单与下载响应都不提供摘要，`hash_verified=false`、`all_server_hash_verified=false`。`skip` 也只表示本地字节与首次归档 manifest 的本地 SHA-256 一致（本地基线），不代表服务端已认证。本模块不删除任何一端文件；删除策略必须另行审批/校验。 |
| 实时镜像录制以后怎么做？ | **已取消 / 不实施（2026-12-16），不作为当前路线。** 不再为 PC 镜像新增样本流、背压/缺口/重连或流式落盘；`sample_stream.py` 仅保留为独立协议原型。PC 端当前改为**日志会话管理 + 归档 + Excel 导出**（新需求见 PC日志会话管理、[变量标注Excel导入导出](变量标注Excel导入导出.md)，待落盘/待集成）。原设计背景：镜像需要新增带会话/序号/时间戳的样本流，而 `/history/samples` 是扫描 MCAP 的查询接口、`remote.py` 的 UDP 流是易失显示订阅，二者都不能模拟实时镜像。 |

一句话：**Edge 负责“录得全、录得对”；PC 负责“把这些录制搬到另一块磁盘并长期保存”。** 第三轮加固后的增量语义是：**只有摘要对得上才复用已归档字节；对不上（或无摘要可比）就重新下载；`ok` 不是服务端校验证明，更不是删除板端原件的许可。**

## 1. 依赖的现有接口与语义

### 1.1 用到的路由

| 路由 | 客户端用途 | 关键参数 | 响应形状 |
| --- | --- | --- | --- |
| `GET /api/v1/workspace` | `resolve_device_id()` 读取 Edge 侧 `device_id`（可选，不参与 `sync()`） | 无 | `{"devices":[{"device_id","name",...}]}` |
| `GET /api/v1/history/sessions` | 枚举设备会话（升序归档） | `device_id, build_id, from_ms, to_ms, page, page_size, order=asc` | `{sessions, total, page, page_size, has_more}` |
| `GET /api/v1/history/segments` | 枚举会话的分段清单（`size_bytes` 等） | `device_id, session_id, include_incomplete, include_corrupt, verify, page, page_size` | `{segments, total, page, page_size, has_more}` |
| `GET /api/v1/history/samples` | **可选**：导出完整样本视图（JSONL 快照；默认 `include_samples=False`，不请求） | `device_id, session_id, include_incomplete, include_corrupt, order=asc, page, page_size` | `{samples, total, page, page_size, has_more, ...}` |
| `GET /api/v1/history/events` | 导出事件视图（JSONL 快照，默认开启） | `device_id, session_id, order=asc, page, page_size` | `{events, total, page, page_size, has_more}` |
| `GET /api/v1/recordings/{filename}` | 下载 MCAP 分段原始字节 | 路径参数，单段文件名 | 二进制流（`application/mcap`） |

没有使用任何写接口（POST/PUT/DELETE），没有调用录制启停、参数写入、串口或 MCP 工具。客户端**不修改** `History` / `Recorder` 的数据与行为。

### 1.2 鉴权与 TLS（不绕过，不降级）

- Edge 的 `/api/v1/history/*` 与 `/api/v1/recordings/*` 都经过 `require_edit(request)`：在 Edge 角色下，`principal()` 只有在 **HTTPS + `Authorization: Bearer <token>`** 且 token 的 SHA-256 命中 `settings.pairing` 时才放行；否则只剩本机回环的 `require_local` 通道。客户端不利用也不绕过这条规则。
- `HistorySync` 在所有请求上带 `Authorization: Bearer <token>`（包括下载），没有匿名重试、没有“先试无 token”、没有跳过鉴权的开关。
- **TLS 校验始终开启**：HTTPS 使用 `ssl.create_default_context()`；传 `ca_file` 时加载该 PEM CA；显式保持 `CERT_REQUIRED` 与 `check_hostname=True`。没有 `verify=False` 之类的参数；证书/主机名不匹配直接失败，且不可重试。
- **不跟随重定向**：自定义 `HTTPRedirectHandler` 拒绝 301/302/303/307/308，避免 token 被带到另一主机；`ProxyHandler({})` 禁用环境 HTTP 代理，避免本机代理截获 Bearer。
- **明文 HTTP 策略**：非回环地址一律拒绝 `http://`；回环地址仅允许无 token 的预览；带 token 的明文 HTTP 仅在显式 `allow_insecure_http=True` 时允许（**仅供本地自动化测试**），默认拒绝。该开关不是鉴权绕过——token 仍按原样发送；真实 Edge 仍必须是 HTTPS。
- 客户端拒绝带用户名/密码的 `base_url`、拒绝带 `/api/v1` 等路径或查询串的 `base_url`（只填到端口）。

### 1.3 Token 卫生

- token 只存在 `_Http` 实例的私有字段和请求头中；`HistorySync.__repr__` 仅显示 `token='***'`。
- 日志只记录方法、路径、状态码、尝试次数、分段名/偏移量，不记录请求头、URL 查询串或 token。
- 异常消息和 `SyncReport` / `sync-report.json` / `manifest.json` / `session.json` 不包含 token 或 Authorization；若服务端错误 `detail` 回显了凭据，`_Http.redact()` 会把 token 与 `Bearer ...` 统一替换为 `***`。
- 客户端不把 token 写入归档目录；调用方应从环境变量、系统凭据存储或本地密钥文件读取，**不要写进仓库、设计文档或报告**。

### 1.4 `device_id` 映射（重要）

Edge 的 `history` 查询与下载目录都按 **Edge 自己的设备键**组织：

- Edge 的 `device_id` 是 `History` / `Recorder` 里的 `unit.key`：真实串口场景形如 `serial-<16 位 hex>`；demo Edge 为 `<edge_id>-mcu`。它出现在 Edge `/api/v1/workspace` 的 `devices[].device_id` 中，也记录在每次录制会话的 `device_id` 字段和 MCAP 元数据里。
- Host 工作区的 `device_id` 是 **Host 本地别名**，形如 `edge-<digest(edge_id)[:16]>`；Host 转发 `/history/*` 时会在 `history_remote()` 里把别名换成 Edge `remote_id(unit)`。**不要把 Host 的 `edge-...` 键直接发给 Edge**。
- 反面风险：`device_id` 在 `History` 里只是过滤条件。给 Edge 传一个不存在的/Host 风格的 id，接口不会报 4xx，而是返回**空列表**。因此 `sync()` 可能得到 `report.ok == true` 但 `sessions.total == 0`——这通常意味着映射错了或确实没有历史。请先用 `resolve_device_id()`：
  - `resolve_device_id(base_url, ca_file=..., token=..., name=...)` 读 `/api/v1/workspace`；只有一台设备时直接返回；多台时必须传 `name`（精确匹配 `name`/`alias`）或显式指定 `device_id`，否则抛 `HistorySyncConfigError`。
  - 也可以从 Edge 的 `workspace.devices[].device_id` 或会话项里的 `device_id` 直接取值。
- **归档必须直连 Edge**：当前 Host 的 `/api/v1/recordings/{filename}` 和 `GET /api/v1/recordings` 只读 Host 本地的 `bench.recorder.folder`，**不代理远端 Edge 的录制文件**；只有 `/api/v1/history/*` 会经 `history_remote()` 转发。把 `HistorySync` 指向 Host 时，历史清单可能来自 Edge，但下载会落到 Host 本地目录（多数情况下 404）。因此本原型的 `base_url` 语义是 Edge 根地址（Host 只适用于归档其**本机**录制的场景，通常仅回环、无 token）。
- 若后续需要“经 Host 统一归档多台 Edge”，必须先给 Host 增加 `/recordings` 的受控代理（或提供 Edge 直连地址/成对 CA+token 的配置），这不在本原型范围。

### 1.5 分页

- 所有列表接口复用 `History._envelope()`：`{key, total, page, page_size, has_more}`；`has_more = page * page_size < total`。
- 客户端始终发送 `page` 与 `page_size`（受 `PAGE_LIMITS` 约束：sessions ≤200、segments ≤500、samples ≤10000、events ≤1000）；默认页大小 100/100/1000/500，归档时全部按 `order=asc` 分页，直到 `has_more == false`。
- **第三轮起 `include_samples` 默认 `False`**：默认归档只拉 sessions/segments/events，不请求 `/history/samples`、不生成 `samples.jsonl`，避免把可能远大于 MCAP 的派生样本 JSONL 拉回来、拖慢或撑大归档。需要样本快照时显式 `HistorySync(..., include_samples=True)` 或 `sync(include_samples=True)`；启用后仍按 samples 页大小（默认 1000）分页，不传 `max_points`，得到完整（非降采样）样本视图。
- 若响应缺少布尔 `has_more`，用 `total` 与响应自己的 `page_size` 推导；二者都缺失、或 `has_more=true` 但本页为空、或超过 100000 页，均抛 `HistorySyncProtocolError`，**不把不完整分页当成归档完成**。
- 说明：`/history/samples` 在未传 `max_points` 时返回完整（非降采样）样本；开启 samples 归档时不传 `max_points`。若调用 `iter_samples` 时传了 `max_points`，导出的就是降采样视图，不等价于完整数据。

### 1.6 错误状态约定

| HTTP 状态 | 典型来源 | 客户端行为 |
| --- | --- | --- |
| 401/403 | 缺失/错误 Bearer、来源校验失败 | 不重试，抛 `HistorySyncHTTPError`；不会尝试其他鉴权路径 |
| 404 | 会话/分段不存在、`/recordings` 文件名不合法或文件不存在、旧服务没有路由 | 不重试；下载场景记入 `report.errors` 后继续其他分段 |
| 409 | Host 无法转发到 Edge、Edge 远程设备标识尚未建立（Host 侧）；对 GET 是暂时性的 | **有限重试**（默认 2 次，另有 408/425/429/5xx） |
| 422 | 查询参数不会被 `History` 接受（如页大小、时间、`verify` 等） | 不重试，保留服务端 `detail`（已脱敏、截断） |
| 5xx | 网关/Edge 暂时故障 | 有限重试 |
| 3xx | 重定向 | 不跟随，作为错误返回 |
| TLS 证书/主机名失败 | CA 不匹配、过期、主机名不在 SAN | 不重试，也不降级为不校验 |
| 连接拒绝/超时/读中断 | 网络故障、服务停止 | 重试；下载中断保留 `.part`，下次可从断点继续（若服务端支持 Range） |

当前 Host 的 `history_remote()` 已改为尽量保留 Edge 的 404/422/5xx 业务状态（仅代理不可达/`remote_id` 未建立映射为 409），因此上面的“404/422 不重试、409 可重试”与现有代码一致。下载发生在 Edge 直连，状态由 Edge 直接返回。

## 2. 模块 API

文件：[gateway/smartcar_debug/history_sync.py](../gateway/smartcar_debug/history_sync.py)（仅标准库；不 import `app`/`workbench`/`history`/`recording`）。

### 2.1 入口

```python
from smartcar_debug.history_sync import HistorySync, resolve_device_id

base = "https://192.168.1.20:8765"          # 只到端口，不要带 /api/v1
ca = r"C:\SmartCar\edge-ca.pem"             # 私有 CA；无则用系统信任库
token = os.environ["SMARTCAR_EDGE_TOKEN"]   # 不要硬编码/写日志
device_id = resolve_device_id(base, ca_file=ca, token=token, name="E18")

sync = HistorySync(
    base,
    device_id=device_id,                     # Edge-facing id，不是 Host 的 edge-...
    destination=r"D:\SmartCarArchive",       # PC 归档根目录
    ca_file=ca,
    token=token,
    retries=3, backoff=1.0,                  # 失败重试策略
    # include_samples=False 是默认值：只归档 MCAP + events；需要样本 JSONL 时显式 True
)
report = sync.sync()
if not report.ok:
    raise SystemExit(f"同步未完成：{len(report.errors)} 个错误")
print(report.counts())
print(report.integrity)                      # 区分 server / manifest / unverified 三种摘要状态
if not report.integrity["all_server_hash_verified"]:
    print("注意：并非所有段都有服务端摘要认证（当前真机 Edge 恒为 False），不要据此删除板端原件")
```

构造参数（全部关键字，除 `base_url`）：

| 参数 | 默认 | 说明 |
| --- | --- | --- |
| `base_url` | 必填 | Edge 根地址；`http` 仅回环且默认不得带 token |
| `device_id` | 必填 | Edge-facing 设备 id；必须能安全用作目录名（ASCII `[A-Za-z0-9_][A-Za-z0-9._-]*`） |
| `destination` | 必填 | 本地归档根目录；可不存在，首次写入时创建；已存在则必须是目录 |
| `ca_file` | `None` | HTTPS 的 PEM CA；文件必须存在可读；HTTP 下不允许 |
| `token` | `""` | Bearer token；空串表示不带 Authorization；禁止控制字符/首尾空白 |
| `timeout` | `30.0` | 单次连接/读超时秒数（0–600）；Edge 下载限速时不要设太小 |
| `retries` | `2` | 首次之外的重试次数（0–20） |
| `backoff` | `0.5` | 指数退避基数秒；`retry-after` 被尊重（上限 30s，总延迟上限 60s） |
| `chunk_size` | `65536` | 下载/读取块大小（1024–4 MiB） |
| `page_sizes` | `{sessions:100, segments:100, samples:1000, events:500}` | 各资源页大小，不得超过 `PAGE_LIMITS` |
| `include_samples` | **`False`** | 是否导出 `samples.jsonl`；默认关闭以避免拉取大样本 JSONL，只看 MCAP/事件的归档无需开启；需要时显式 `True` 或 `sync(include_samples=True)` |
| `include_events` | `True` | 是否导出 `events.jsonl`（体积通常较小，默认保留） |
| `include_incomplete` | `False` | 是否归档 `.mcap.incomplete`/未完成分段；默认只归档已完成段 |
| `include_corrupt` | `True` | 是否包含清单里标记 corrupt 的已完成段；保留证据优先 |
| `allow_insecure_http` | `False` | **仅测试**：允许回环 HTTP 带 token；生产不要用 |

### 2.2 分页查询（只读）

以下生成器逐页请求并逐条 yield，自动带上本实例的 `device_id`，按 `has_more` 翻页；`max_items` 可用于限量采样，默认不限制：

- `iter_sessions(*, build_id=None, session_id=None, status=None, incomplete=None, origin=None, from_ms=None, to_ms=None, order="asc", max_items=None)`
- `iter_segments(*, session_id=None, build_id=None, include_incomplete=None, include_corrupt=None, verify="auto", max_items=None)`（`include_incomplete`/`include_corrupt` 缺省继承实例设置）
- `iter_samples(*, session_id=None, build_id=None, var_key=None, var_keys=None, call_site=None, source=None, line=None, from_ms=None, to_ms=None, from_us=None, to_us=None, max_points=None, include_incomplete=None, include_corrupt=None, order="asc", max_items=None)`
- `iter_events(*, session_id=None, build_id=None, kind=None, kinds=None, var_key=None, call_site=None, source=None, line=None, actor=None, request_id=None, level=None, text=None, text_contains=None, from_ms=None, to_ms=None, from_us=None, to_us=None, order="asc", max_items=None)`

`var_keys` / `kinds` 会按 Edge 路由要求用逗号连接为单个查询参数；布尔值编码为 `true`/`false`。

### 2.3 单段下载

```python
result = sync.download_segment(
    "0123456789abcdef0123456789abcdef-0000.mcap",
    session_id="0123456789abcdef0123456789abcdef",   # 或传 target_dir=...
    expected_size=9000,
    expected_hashes={"sha256": "..."},               # 可选：服务端/调用方提供的摘要
    manifest_sha256=None,                            # 可选：上次归档 manifest 记录的本地 SHA-256
    overwrite=False,
)
# result.status: "downloaded" | "skipped"
# result.size/sha256/hash_verified/manifest_hash_verified/hash_source/attempts
```

- `filename` 必须是单个安全 MCAP 文件名（`.mcap` 或 `.mcap.incomplete`）；`../`、`..\`、绝对路径、盘符、路径分隔符、控制字符、Windows 保留设备名一律抛 `HistorySyncPathError`，**不会发请求、不会写文件**。
- `session_id` → 归档到 `<dest>/<device>/sessions/<session>/recordings/<filename>`；`target_dir` 可显式指定本地目录；二者至少给一个。
- **只有摘要匹配才 skip**：已存在文件必须在大小（若有 `expected_size`）匹配，并且**至少一个摘要锚点**（`expected_hashes` 服务端摘要 / `manifest_sha256` 本地基线）匹配；两者同时给出时都必须匹配，才返回 `status="skipped"`、不重新下载。两者都不给（或 manifest 无摘要）时即使大小相同也重新下载，不再“仅凭大小跳过”。
- 大小或任一摘要不匹配 → 自动重下，用 `.part` + `os.replace` 原子替换；无服务端摘要时，新下载字节必须与 `manifest_sha256` 一致，否则重试后抛 `HistorySyncIntegrityError`（旧目标不被替换、坏 `.part` 删除）；有服务端摘要时以服务端摘要为准。`overwrite=True` 强制重下（仍会校验服务端摘要与提供的 manifest 基线）。
- `hash_verified` 仅表示服务端摘要匹配；`manifest_hash_verified` 表示匹配 manifest 本地基线；`hash_source` 为 `"server"`/`"manifest"`/`"none"`。`sync()` 会自动读取 manifest 并传入 `manifest_sha256`，直接调用 `download_segment` 的调用方需自行传入（见 4.1）。
- 返回 `SegmentDownload`；失败抛类型化异常（见 2.6）。

### 2.4 增量归档

```python
report = sync.sync(
    build_id=None,
    session_ids=None,             # 只归档指定会话（其余忽略）
    from_ms=None, to_ms=None,     # 仅过滤 sessions
    include_samples=None,         # 覆盖实例默认（实例默认 False，不导 samples）
    include_events=None,
    include_incomplete=None,
    include_corrupt=None,
    refresh_snapshots=False,      # True：即使稳定会话也重导 events/samples
    save_report=True,             # 原子写 <dest>/sync-report.json
)
```

`SyncReport` 字段与方法：

- `ok: bool`：`errors` 为空且所有会话 `status == "complete"`。**只表示流程完成，不是服务端校验证明**。
- `counts()`：`sessions{total,complete,partial,failed}`、`segments{downloaded,skipped,failed,bytes_downloaded}`、`events{...}`、`samples{...}`。
- `integrity: dict`：归档段的摘要验证汇总（也写入 `sync-report.json`）：`segments`（成功归档的 downloaded+skipped 段数）、`server_hash_verified`、`manifest_hash_verified`、`unverified_segments`、`skipped_without_digest`（应为 0）、`failed_segments`、`all_server_hash_verified`、`all_digest_verified`。语义见 4.1。
- `sessions: list[SessionReport]`：`session_id, directory, status("complete"|"partial"|"failed"), segments[SegmentResult], events, samples, errors`。
- `errors: list[dict]`：`scope("session"|"segments"|"metadata"|"segment"|"events"|"samples"|"manifest"), type, message, session_id?, segment?, status?, attempts?`；错误消息已脱敏。
- `to_dict()` 可 JSON 序列化，也可直接读 `sync-report.json`。

行为：

1. 分页列出会话（升序）→ 逐会话分页列出分段 → 逐段先读本地 manifest 的 SHA-256 基线（与可选服务端摘要）；全部匹配才跳过，否则重新下载并校验（见 4.1）。manifest 缺失/无摘要/非法时绝不按大小跳过。
2. 每个会话导出 `session.json`、`segments.json`；按开关导出 `events.jsonl`（默认开）、`samples.jsonl`（**默认关**，显式 `include_samples=True` 才导）；均为升序、每行一个 JSON 对象、完整拉完后再原子替换，写入失败不破坏旧文件。
3. 会话 `stopped_at != null`、非 active/unfinished，且 `updated_at` 与本地 manifest 记录一致，且 manifest 中对应快照 `complete=true`、本地文件存在**且本地 SHA-256 仍等于 manifest 的 `sha256`** 时，**跳过 events/samples 的重查询**；`refresh_snapshots=True` 可强制重导。本地快照被篡改/缺失、或 manifest 无摘要时重新导出。活跃会话每次都会重导快照。
4. 列表查询失败（会话枚举、TLS、鉴权、不可达）直接抛异常，不产生误导性报告；单段下载或单个快照失败记入报告并继续其余工作，最后 `report.ok` 为 `False`。没有 `strict` 模式；调用方应检查 `report.ok`/`report.errors`，并进一步查看 `report.integrity` 的 `all_server_hash_verified` / `unverified_segments` / `skipped_without_digest`（或退出码由上层/CLI 负责）。
5. 归档是只增不删：服务端不再列出的旧会话/旧分段不会从 PC 删除；manifest 合并保留已有分段条目。
6. `sync()` 结束时（`save_report=True`）原子替换 `<destination>/sync-report.json`（含 `integrity`）；即使部分失败也会写入，供排查。

### 2.5 设备映射助手

```python
device_id = resolve_device_id(base_url, *, ca_file=None, token="", name=None,
                              timeout=30.0, retries=2, backoff=0.5,
                              allow_insecure_http=False) -> str
```

读取 `GET /api/v1/workspace`，从 `devices[]` 返回唯一匹配的 `device_id`（校验可安全用作目录名）。0 台或多台且无法唯一确定时抛 `HistorySyncConfigError`；鉴权/TLS/网络失败按普通 HTTP/传输错误抛出。**这是一个可选的便捷函数**，不是 `sync()` 的前置强制步骤；直接持有 Edge `device_id` 的调用方无需额外请求。

### 2.6 异常类型

| 异常 | 含义 |
| --- | --- |
| `HistorySyncError` | 基类（所有可预期失败的消息均 token-safe） |
| `HistorySyncConfigError(…, ValueError)` | 参数/URL/CA/token/destination/页大小非法 |
| `HistorySyncPathError(…, ValueError)` | 服务端文件名/会话 id 越界、符号链接目标等路径安全问题 |
| `HistorySyncProtocolError` | 响应不是预期 JSON/envelope、分页信息缺失、哈希字段格式错误等 |
| `HistorySyncHTTPError` | 非成功 HTTP；属性 `status/method/path/detail/retryable/attempts/retry_after` |
| `HistorySyncTransportError` | TLS/连接/读失败；`retryable/attempts`；TLS 失败 `retryable=False` |
| `HistorySyncIncompleteError(HistorySyncTransportError)` | 下载长度不足；`.part` 保留；默认可重试 |
| `HistorySyncIntegrityError` | 大小/服务端摘要不匹配，或无服务端摘要时新下载字节与 manifest 基线 `sha256` 不符；最终文件永不落位；可重试（重试时丢弃坏 `.part`），重试耗尽后该段 `failed`、`report.ok=false` |

辅助函数：`safe_segment_filename(name)`、`segment_hashes(item)`、`response_hashes(headers)`、`resolve_device_id(...)`。常量：`HISTORY_PATHS`、`RECORDING_PATH`、`PAGE_LIMITS`、`DEFAULT_PAGE_SIZES`、`RETRYABLE_STATUSES`。

## 3. PC 归档目录布局

```text
<destination>/
  sync-report.json                              # 最近一次 sync 的报告（原子替换；无 token）
  <device_id>/sessions/<session_id>/
    session.json                                # 服务端 /history/sessions 的会话对象快照
    segments.json                               # 本次 /history/segments 返回的分段条目列表
    manifest.json                               # 本地归档清单 + 校验信息（权威的本地状态）
    events.jsonl                                # 事件快照（升序，一行一个 JSON 对象）
    samples.jsonl                               # 样本快照（升序；默认不生成，仅 include_samples=True 时）
    recordings/
      <session_id>-0000.mcap                    # 校验通过后原子落位；字节与服务端一致
      <session_id>-0001.mcap.incomplete         # 仅 include_incomplete=True 时；可能是写入中快照
      <session_id>-0002.mcap.part               # 仅传输中/失败后保留；成功后消失
```

- `manifest.json` 关键字段：`schema, device_id, session_id, session_updated_at, session_status, session_stopped_at, stable, complete, updated_at, integrity{segments,server_hash_verified,manifest_hash_verified,unverified_segments,all_server_hash_verified,all_digest_verified}, segments[{name,size,sha256,hash_verified,hash_source,complete,incomplete,corrupt,downloaded_at}], events{status,complete,count,total,sha256,hash_verified,hash_source,file,updated_at}|null, samples{...}|null`。
  - `segments[].sha256` 是客户端首次归档时计算的本地基线；`hash_verified` 仅服务端摘要匹配时为 `true`；`hash_source` 为 `"server"`/`"manifest"`/`"none"`（见 4.1）。`integrity` 是显式验证状态汇总；`complete` 仍只表示流程完成，不等于 `all_server_hash_verified`。
- 所有 JSON 写入都使用同目录临时文件 `*.tmp` → `flush` → `fsync` → `os.replace`；下载使用 `<filename>.part` → 校验 → `os.replace`。临时文件不跨目录，归档目标必须在 `destination` 内（`_ensure_within` 解析真实路径校验，拒绝符号链接逃逸）。
- **单写者假设**：同一 `<destination>/<device>/<session>` 同时只允许一个 `HistorySync` 进程写入；`.tmp`/`.part` 文件名是确定性的，未加文件锁。需要并行/定时任务时由上层加锁或分目录。
- 归档目录内不保存 token、Authorization、请求头或 `base_url` 的凭据信息（`base_url` 已禁止内嵌用户名/密码）。

## 4. 校验、重试与断点

### 4.1 大小、摘要与跳过（第三轮加固）

**跳过不是“存在即跳过”。** `sync()` 只为已完成段建立 manifest 基线；完整段只有在以下条件全部满足时才 `skipped`：

1. 本地目标是普通文件（非符号链接），大小与清单 `size_bytes`（如有）一致；
2. 至少有一个摘要锚点：服务端清单/响应头摘要，或本地 manifest 中首次归档时记录的 `sha256`；
3. 所有可用摘要都匹配：服务端摘要（如有）与 manifest `sha256`（如有）逐项一致。

若 manifest 缺失、该条目无 `sha256`/摘要非法，且服务端也未给摘要：**不跳过**，重新下载；首次/重建基线后记 `hash_source="none"`、`hash_verified=false`（见下）。任何情况下都不允许仅凭“大小相同”跳过。旧版本/人工编辑造成的 manifest 无摘要同样按此处理。直接调用 `download_segment` 时，只有传 `expected_hashes`（服务端摘要）或 `manifest_sha256`（本地基线）且匹配才会 skip；两者都不传时重新下载（不再仅凭 `expected_size` 跳过）。`sync()` 会自动读取 manifest 并传入 `manifest_sha256`。

**摘要字段**（`SegmentResult` / `SegmentDownload` / manifest entry）：

| 字段 | 含义 |
| --- | --- |
| `hash_verified` | **仅**服务端清单/下载响应头给出的摘要匹配时为 `true`；当前真机 Edge 无摘要，因此恒为 `false`。Edge 以后提供摘要时客户端自动校验并置 `true` |
| `manifest_hash_verified` | 本地字节与归档 manifest 首次记录的 SHA-256 匹配时为 `true`（出现在 `SegmentResult` / `SegmentDownload`；manifest 条目用 `hash_source` 表示，不重复存该布尔） |
| `hash_source` | `"server"`（服务端摘要匹配）/ `"manifest"`（无服务端摘要，靠 manifest 基线匹配）/ `"none"`（新下载且无服务端摘要、无旧基线，或旧基线缺失） |

**支持的服务端摘要形状**（可选）：

- 分段条目：`sha256`/`sha_256`/`sha256_hex`、`md5`/`md5_hex`、`hashes{sha256,md5}`、`hash`/`checksum`/`content_hash`/`digest`（`sha256:<hex>`、`md5:<hex>` 或裸 64/32 位 hex）。
- 下载响应头：`X-Content-SHA256` / `X-Checksum-SHA256`、`X-Content-MD5` / `X-Checksum-MD5` / `Content-MD5`（base64 或 hex）、`Content-Digest` / `Digest` 中 `sha-256`/`md5` 项。
- 元数据与响应头同时给出同一算法但值不同 → `HistorySyncIntegrityError`；格式错误 → `HistorySyncProtocolError`；任何预期摘要不匹配 → 不落位并（有限次）重下；最终失败时 `.part` 删除，最终文件保留旧值/不存在。

**分场景行为**：

- **有服务端摘要**：以服务端摘要为准；下载后校验所有服务端摘要，不匹配 → `HistorySyncIntegrityError`（删除坏 `.part`，有限重试），最终不落位；匹配 → `hash_verified=true`、`hash_source="server"`。本地旧文件只要与服务端摘要或 manifest 基线任一不符就重下。新下载通过服务端摘要即接受并刷新 manifest 基线（例如 Edge 后来开始提供摘要，或同长度段被重新生成/替换；旧 manifest 基线与服务端摘要不同时记录 warning，以服务端摘要为准，`manifest_hash_verified` 可能为 `false`）。
- **无服务端摘要、有 manifest 基线**（当前真机第二次起）：先比对本地文件 SHA-256 与 manifest `sha256`；一致 → `skipped`，`hash_verified=false`、`manifest_hash_verified=true`、`hash_source="manifest"`。不一致（**同长度单字节篡改也会被发现**）→ 重新下载；新下载字节必须再次匹配 manifest `sha256`，仍不符 → 重试后 `HistorySyncIntegrityError`、该段 `failed`、`report.ok=false`，坏 `.part` 删除且不替换旧目标。重下匹配 → `downloaded`、`hash_verified=false`、`manifest_hash_verified=true`、`hash_source="manifest"`。
- **无服务端摘要、无 manifest 基线**（首次归档、manifest 被删、条目无摘要）：**不跳过**，重新下载；下载只受大小/传输校验约束，成功后 `hash_verified=false`、`hash_source="none"`，manifest 以本次本地 SHA-256 作为以后基线。此状态是“未验证首下（TOFU）”，计入 `integrity.unverified_segments`。
- **活跃 `.mcap.incomplete`**（仅 `include_incomplete=True`）：文件可能增长，**不按旧 manifest 基线跳过**；每次启用都重新拉当前前缀并更新基线与 `size`（服务端有摘要时仍按摘要校验）。仅完成段享受基于 manifest 的增量跳过。
- **快照 `events.jsonl` / `samples.jsonl`**：跳过前同样校验本地 SHA-256 与 manifest 的 `sha256`；不符/缺失 → 重新导出。服务端不提供快照摘要，故 `hash_verified=false`；跳过时 `manifest_hash_verified=true`、`hash_source="manifest"`，新导出 `hash_source="none"`。

**report / manifest 的明确状态**：

- `SyncReport.integrity`（也写入 `sync-report.json`）：`segments`（成功归档的 downloaded+skipped 段数）、`server_hash_verified`、`manifest_hash_verified`、`unverified_segments`（无任何基线匹配的新下载）、`skipped_without_digest`（应恒为 0；若不为 0 即存在未校验跳过，属缺陷）、`failed_segments`、`all_server_hash_verified`、`all_digest_verified`。
- `manifest.integrity`：`segments`（manifest 保留条目数）、`server_hash_verified`、`manifest_hash_verified`、`unverified_segments`、`all_server_hash_verified`、`all_digest_verified`。
- `all_server_hash_verified=true` 要求所有归档段都由服务端摘要验证且无失败段；**当前真机无摘要时恒为 `false`**。`all_digest_verified=true` 只表示所有归档段至少与本地 manifest 基线或服务端摘要之一匹配（首次无 hash 的新下载为 `false`，直到下一次通过基线校验或被服务端摘要覆盖）。`ok` / `complete` 不蕴含这两者。

**大小**：

- 清单里 `size_bytes`（分段条目）→ 已完成段必须严格相等；`.mcap.incomplete` 的清单大小可能滞后，**不做严格相等要求**（仅记录实际大小）。
- 响应 `Content-Length`（200）/ `Content-Range` 总长度（206）若存在，则最终大小必须相等。
- 下载结束为空且预期非 0 → `HistorySyncIncompleteError`。

**不能以同步成功作为删除板端原件的依据**：`report.ok`、`manifest.complete` 只表达“本次拉取/归档流程无错误”，不证明字节得到服务端摘要认证。当前真机 Edge 的清单与下载响应均无摘要，`hash_verified=false`、`all_server_hash_verified=false`；`skip` 只说明本地字节与首次归档 manifest 的 SHA-256 一致，无法证明首次下载的字节在服务端就完全正确（TOFU），也无法防止首次传输中的同长度替换。即使未来 `all_server_hash_verified=true`，本模块也不删除任何一端文件；删除板端原件必须另行设计策略/人工确认，并保留足够副本。

### 4.2 重试与退避

- 默认最多 3 次尝试（`retries=2`）：首次 + 2 次重试；`backoff=0.5` 指数退避（0.5s、1s；`Retry-After` 优先，单次上限 30s，总延迟上限 60s）。
- 可重试：连接失败/超时/读异常/chunk 截断；`408, 409, 425, 429` 与全部 `5xx`；下载的 `416`（本地 `.part` 已不匹配远端时丢弃并重来）；摘要/基线校验失败（`HistorySyncIntegrityError`，重试前丢弃坏 `.part`）。
- 不重试：`401/403`、`404`、`422`、其它 `4xx`、`3xx`、TLS 校验失败、路径安全错误、协议格式错误（分页 envelope/哈希字段）。
- 重试按请求/分段独立进行；分页或快照中途失败不会保留不完整 JSONL（临时文件删除，旧版本保留）；下次 `sync()` 从头重取该资源。

### 4.3 下载中断与断点（`.part`）

1. 若 `recordings/<filename>.part` 已存在（上次失败/进程被杀），下一次请求带 `Range: bytes=<part_size>-`。
2. 服务端返回 `206` + `Content-Range: bytes start-end/total` 且 `start == part_size` → 追加写入 `.part`；再次校验最终大小与 hash。
3. 服务端忽略 Range 返回 `200` → 以 `wb` 重写 `.part`（从头开始），**不会**把完整响应追加到旧前缀后面导致损坏；这在当前 Edge 上是正常回退路径。
4. 服务端返回 `416` 且本地有 `.part` → 丢弃该 `.part` 并从零重试。
5. 传输提前结束（Content-Length/预期大小未满足、读异常）→ `HistorySyncIncompleteError`/`HistorySyncTransportError`，`.part` 保留供下次续传，最终文件不出现。
6. hash 不匹配 → 删除坏 `.part` 后重试；最终失败时也不落位。
7. 成功后 `os.replace(part, target)` 原子改名；旧文件在替换前始终可用。

**当前 Edge 的限速与回退（第三轮未改 app.py）**：`app.py` 的 `download_recording()` 目前用 `StreamingResponse` 逐块 `read(64KB)` + `await asyncio.sleep(0.125)`，且不处理 `Range`、不发送 `Content-Length`/`Accept-Ranges`/摘要头。因此：

- 中断后重试在当前 Edge 上会**从头下载**（`.part` 仍会保留，待 Edge 以后支持 206 时即可真正续传）；
- **下载吞吐受 Edge 限速约束**：64KiB / 0.125s ≈ 0.5 MiB/s（理论约 512 KiB/s），128 MiB 段约需 4.3 分钟；PC 侧 `chunk_size` 调大或并发都绕不过服务端每 64KiB 的 sleep。**本轮按要求未修改 `app.py` 的限速**，只把归档默认的 `include_samples` 改为 `False`，避免额外拉取可能很大的 samples JSONL（显式开启后 samples 页大小默认 1000、`events` 页大小默认 500，仍会通过分页 GET 产生额外耗时；MCAP 下载吞吐本身不变）。`timeout` 是单次读超时而非总时长，默认 30s 足够覆盖 0.125s 的分块间隔，但网络慢时应适当调大；
- 已完成段的最终大小靠清单 `size_bytes` 与预期校验；流本身无 `Content-Length` 时无法在传输层判断长度，依赖清单大小；
- 归档 `include_incomplete=True` 的活跃段时，清单大小可能滞后且服务端可能仍在追加；本原型按“可读前缀快照”归档并在 manifest 标记 `incomplete=true`，不保证字节级一致性或 hash（若服务端没给），且**每次开启都重新拉取当前前缀、不按旧 manifest 基线跳过**。**生产归档建议保持默认 `include_incomplete=False`**，只归档已关闭的段。

### 4.4 文件名与路径安全

- 服务端返回的分段名是不可信输入；只有匹配 `^[A-Za-z0-9][A-Za-z0-9._-]*\.mcap(?:\.incomplete)?$` 且不含路径成分/控制字符/保留名/超长（>200）的名字才接受。`../x.mcap`、`..\x.mcap`、`a/b.mcap`、`C:\x.mcap`、`/abs/x.mcap`、`con.mcap`、`evil.exe` 等直接抛 `HistorySyncPathError`，不发出 `/recordings` 请求。
- `session_id` 非安全目录名时整会话失败（不创建目录、不阻断其它会话）；`device_id` 在构造时校验。
- 目标路径解析后必须仍在对应归档根目录内；`recordings/<name>` 或 `.part` 是符号链接（指向内部也一样）均拒绝，不跟随、不写穿；`target_dir` 场景同样受其根目录约束。

## 5. 测试与验证

文件：[tests/test_history_sync.py](../tests/test_history_sync.py)。全部为标准库 `unittest`，不依赖 pytest，不需要真实板子/串口/香橙派。运行：

```powershell
$env:PYTHONWARNINGS = "ignore"
python -m unittest tests.test_history_sync -v
```

第三轮实际结果（Python 3.14.2，Windows；2026-12-16）：

```text
Ran 45 tests in 29.201s
OK (skipped=1)
```

同一环境下的全量 discover（`python -m unittest discover -s tests -p "test_*.py"`；含其它并行任务新增测试，以及随后落地的独立 `tests/test_round3_regression.py`）本轮最终实测为 `Ran 822 tests in 342.992s / OK (skipped=2)`（EXIT=0）。独立回归文件单独复跑为 `Ran 21 tests in 8.778s / OK`，其 `HistorySyncIntegrityRegressionTests` 2 项（无摘要同长度篡改检测与修复、重下仍不符失败后恢复）均通过。全量总数会随其它模块继续增补而变化，历史同步单文件以 45 项为准；全量中本文件贡献 1 个符号链接权限 skip，另一个 skip 来自其它并行模块。

唯一 skip 是本文件的 `test_symlinked_target_is_not_followed`：当前 Windows 用户没有创建符号链接的权限（`OSError`），测试显式 `skipTest`；路径越界/恶意名字/跨目录写仍由其它用例覆盖。TLS 用例与本机真实 Edge 应用契约用例依赖系统 `openssl`（Git for Windows 自带可用）；找不到 `openssl` 时会跳过并在输出中注明。

覆盖矩阵：

| 类别 | 用例要点 |
| --- | --- |
| 分页 | 3 会话/每会话多段/多事件/多样本，页大小强制为 2；断言 sessions/segments/samples/events 都翻页；`order=asc`；缺少 `has_more`+`total`、`has_more=true` 但空页均抛协议错误，不静默截断 |
| 增量与重复跳过 | 第一次全量下载 6 段（39,000 字节）；第二次 0 下载、0 events/samples 重查，文件 mtime 不变，且 6 段均 `skipped` 且 `manifest_hash_verified=True`/`hash_source="manifest"`；`refresh_snapshots=True` 只重导快照；本地同大小内容被改（有服务端 hash）或截断时只重下受影响段；单段直调 `download_segment` 的跳过（必须传摘要）与 `overwrite=True` |
| 第三轮完整性（无服务端摘要） | 默认 mock 无任何 hash：首次 `hash_verified=False`/`hash_source="none"`、`integrity.unverified_segments=6`；同长度单字节篡改后二次 sync → 仅该段重下（downloaded=1/skipped=5）、字节恢复、`manifest_hash_verified=True`、`skipped_without_digest=0`、`all_server_hash_verified=False`、`all_digest_verified=True`；修复后第三次全 skip；manifest 缺失 → 该会话 3 段全部重下而非 skip；单条 manifest 无 `sha256`（含被篡改文件）→ 仅该段重下；重下字节仍与 manifest 基线不符 → 重试 2 次后 `HistorySyncIntegrityError`、failed=1、`report.ok=false`、无 `.part`、旧基线保留，恢复服务端字节后可重下修复；服务端后来提供 hash 且内容变更 → 以服务端摘要为准重下并更新基线；`download_segment` 无任何摘要时绝不 skip，传 `manifest_sha256`/`expected_hashes` 才 skip；默认 `include_samples=False` 不发 samples 请求/不生成文件，显式 `include_samples=True` 才导出 |
| 校验 | 无 hash 时记录本地 SHA-256 且 `hash_verified=false`；清单 `sha256`/`md5`/`hashes`/`hash` 解析；响应头 `X-Content-SHA256`/`Content-MD5`/`Digest` 校验；元数据 hash 错误导致不落位、重试两次、`report.ok=false`，修复后增量重下；`Content-MD5`/`Digest` 格式错误抛协议错误；`report.integrity` 与 `manifest.integrity` 字段在首下/跳过/篡改/失败场景均有断言 |
| 409/404/422 | 409 重试后成功（两个 409 + 两页）；409 重试耗尽抛 `HistorySyncHTTPError(status=409, attempts=2)`；404/422 各只请求一次、不重试、保留 detail；503 重试成功；下载 404 记入报告且其它段继续，下次补下 |
| 下载中断/断点 | 支持 Range：首次只给 3000/9000 字节后断连，重试带 `Range: bytes=3000-` 得 206，最终字节完整；不支持 Range：重试带 Range 但服务端回 200，客户端安全从头重写；`retries=0` 中断后 `.part` 留在原地，下一次运行从 `bytes=3333-` 续传成功；重试耗尽时 `.part` 保留；成功后无 `.part/.tmp` |
| 路径穿越 | 3 个恶意分段名（`../`、`..\`、`nested/`）被拒且未发出下载请求、未在归档外/内写文件，合法 6 段仍归档；恶意 `session_id` 不建目录；直接 `download_segment` 拒绝 `../`、盘符与恶意 `session_id` 且零请求；符号链接（若系统支持）不跟随、不写穿 |
| 鉴权 / token | 错误 token（服务端回显 Authorization）→ 403、无重试、错误/日志均不含 token；`echo_auth` 下的 409 错误也不含 token；成功/失败日志、`sync-report.json`、`manifest.json`、`session.json`、`segments.json`、`repr` 全部断言无 token/Authorization；HTTP 明文带 token 默认拒绝；`allow_insecure_http=True` 仅回环测试 |
| TLS | 本地 openssl 生成 CA/服务器证书（SAN `IP:127.0.0.1,DNS:localhost`）；正确 CA 归档成功；不传 CA（系统信任库）失败、不发 HTTP 请求、`retryable=False`；错误 CA 失败；证书只含其它主机名时主机名校验失败；`_ssl_context` 断言 `CERT_REQUIRED` + `check_hostname=True` |
| 设备映射 | mock 与真实 Edge 一致的“未知 `device_id` → 空列表”语义：错误 id 得到 0 会话且 `report.ok=true`（记录该陷阱）；`resolve_device_id()` 单设备/多设备/按 name/不存在名称；workspace 401/403；用解析出的 id 归档成功 |
| 快照 | events/samples 升序 JSONL、条数、session/device 字段；默认不导 samples、显式 `include_samples=True` 才导出；`include_events=False` 不发对应请求、目录无文件；篡改 `events.jsonl`/`samples.jsonl`（含追加/同长度改字节）→ 仅对应快照重导，恢复字节并满足下一次 manifest 基线跳过；`include_incomplete=False` 默认排除，`True` 时下载 `.mcap.incomplete` 且不把滞后 `size_bytes` 当严格预期；`session_ids` 过滤只归档指定会话 |
| 真实 Edge 应用契约 | 用临时目录 + 合成 MCAP 种子启动**真实** `smartcar_debug.app`（demo Edge、loopback TLS、真实 `pairing` 鉴权中间件、真实 `History` 查询与流式 `/recordings`）；`resolve_device_id` 得到 `<edge_id>-mcu`；`sync()`（显式 `include_samples=True`）归档 2 段/6 样本/事件，下载字节与录制文件逐字节一致；无 hash 下首次 `hash_source="none"`，第二次全跳过且 `hash_source="manifest"`/`all_server_hash_verified=False`；**对已归档 MCAP 做同长度 1 字节篡改后第三次 sync 仅重下该段并恢复原字节**（`hash_verified=False`/`manifest_hash_verified=True`）；无 CA 时真实 TLS 校验失败；Host 风格 `edge-deadbeef` 直连真实 Edge 得到 0 会话（映射陷阱） |
| 其它 | `safe_segment_filename` 白名单/黑名单；构造函数 URL/CA/token/页大小/参数校验；`allow_insecure_http` 边界；`resolve_device_id` 参数类型 |

说明：

- Mock 网关在回环随机端口，按现有 Edge 路由语义实现：鉴权 Bearer 校验、`device_id` 过滤、分页 envelope、按会话过滤、Range/206/416、可中断的流式响应、可选 hash 元数据/响应头、脚本化 409/404/422/503/重定向。它不复用产品 `app.py`，但另有 `RealEdgeAppContractTests` 用真实应用做契约冒烟，两者互相校验。
- 本轮验证时，本机 `127.0.0.1:8765` 上已有 Host 进程是较旧构建：`GET /health` 正常但 `GET /api/v1/history/sessions` 返回 404，因此没有用它做演示，也没有重启/改动它；完整测试使用自建 loopback mock + 临时 Edge 应用。真实板子、串口、香橙派、生产 Host/Edge 均未触碰。
- `sync-report.json` 每次都会重写（含 `started_at/finished_at`），`manifest.json`/`session.json`/`segments.json` 也按设计原子重写；增量语义以分段文件是否重下、快照是否重查为准（测试断言的是 recordings 与 events/samples 的 mtime 不变）。

## 6. 接入建议（产品尚未接线）

1. **入口位置**：下一步在 PC 桌面端/CLI 启动流程里调用 `HistorySync`（后台线程/任务），不要塞进 FastAPI 的请求线程做同步大下载；`HistorySync` 使用阻塞 stdlib HTTP，适合放在工作线程。
2. **配置**：复用 `remote_ca` 作为 `ca_file`；Edge 地址建议单独配置为可编辑的 `sync_endpoint`，不要把 Host 当前选中的 `edge-...` 键直接传给 Edge。token 从既有配对输入/凭据存储读取，只传内存参数，不落归档、不进日志、不进 `sync-report.json`。
3. **流程**：先 `resolve_device_id()`（或显式 Edge `device_id`）→ 预览 `report.counts()` / `report.integrity` → 需要“立即归档”时调用 `sync()`；失败时展示 `report.errors` 并允许重跑（重跑会按 manifest 基线重下损坏/缺失段并断点恢复）。定时同步由上层调度；给同一 destination 加进程锁，避免单写者冲突。**界面/脚本不要只显示 `ok` 或“同步成功”**：至少同时展示 `integrity.all_server_hash_verified`、`unverified_segments`、`skipped_without_digest` 及每段 `hash_source`；当前真机 Edge 无摘要，`all_server_hash_verified` 恒为 `false`。
4. **归档位置**：默认建议用户目录（如 `~/SmartCarDebugArchive`）或可配置盘符；先检查剩余空间（至少当前会话 `size_bytes` 之和 + 余量），配额/清理策略由上层决定（本模块不删除任何归档）。
5. **采样开关**：`include_samples` 默认已是 `False`：MCAP 是完整原始数据，`samples.jsonl` 只是便于离线查询/画图的派生快照；默认归档不拉 samples，需要时显式 `include_samples=True`，或单独调用 `iter_samples` 做筛选导出。`events.jsonl` 体积小，默认保留。samples 与 events 一样没有服务端摘要，不能作为服务端校验证明；显式开启 samples 后默认每页 1000 条，大样本会话会增加分页请求耗时，且不改变 MCAP 下载受 Edge 限速的吞吐。
6. **与现有工具的关系**：归档后的 `recordings/*.mcap` 可直接用现有 `history.read_mcap`/`History` 离线读取或做分析；本原型不把归档接入 `History` 数据库，也不修改 Edge 的记录。不要通过 MCP 暴露归档变量写入（本模块只读）。
7. **建议的 Edge 侧增强（后续、非本原型）**：
   - `History._make_segment_entry()` 为分段增加 `sha256`（录制关闭时算一次并入库，或懒计算缓存）；客户端已支持 `sha256`/`md5` 字段。
   - `/api/v1/recordings/{filename}` 支持 `Range`/`206`/`Content-Range`/`Accept-Ranges`、`Content-Length` 与 `ETag`/`Digest`，并评估去掉/放宽 0.125s 限速；这样 PC 端能真正断点续传并校验传输完整。**本轮未改 `app.py` 的 64KiB/0.125s 限速（约 0.5 MiB/s 上限），也未改客户端的 Range/摘要兼容逻辑。**
   - 若需要“经 Host 归档远端 Edge”，给 Host 增加受控的 `/recordings` 代理（当前缺失；仅有 `/history/*` 代理）。
   - （可选）在 `/health` 或 `/workspace` 暴露历史能力/当前录制设备状态，便于 PC 端在“0 会话”时区分“映射错/无历史/未接线”。
8. **实时镜像已取消（2026-12-16）**：PC 实时镜像录制不作为当前路线，不再实施（原设想的 Edge 样本流协议与 PC 流式写入/重连状态机均不立项）；不能靠轮询 `/history/samples` 模拟。PC 端当前路线改为**日志会话管理 + 归档 + Excel 导出**（见 PC日志会话管理、[变量标注Excel导入导出](变量标注Excel导入导出.md)，待落盘/待集成）。本文的归档库与 [PC同步CLI](PC同步CLI.md) 保留为已有归档能力。
9. **删除/清理策略**：本模块只读归档，不删除任何一端文件；**不得依据 `report.ok` / `manifest.complete` 删除板端原件**。当前真机无服务端摘要时，归档只能做本地 manifest 基线防篡改与大小校验；若业务需要“校验后删除”，必须先让 Edge 提供摘要或与源文件直接比对，并另行实现审批、保留副本和失败回滚策略。

## 7. 未实现边界（明确不做/未验证）

- **未接入产品**：本任务未修改或接入 `app.py`、`workbench.py`、`history.py`、`recording.py`、`mcp_tools.py`、前端、Codex、MCP 工具；`history_sync.py` 只通过 Python API / 测试使用。若仓库另有独立包装脚本（例如 `tools/sync_history_to_pc.py`，由单独任务维护），它只是调用同一 API 的薄封装，不是本模块依赖，也不改变这里的校验/删除边界。没有新增依赖。
- **未做真实硬件验证**：没有连接真实 E18 板子、串口或香橙派；没有在真实 Edge 上跑过 10 分钟/大文件归档；真实应用契约测试是临时 demo Edge + 合成 MCAP + loopback TLS，不等价于现场验收。
- **未做 Host 远端下载代理**：现有 Host 的 `/recordings` 只读本地 recorder 目录；用于远端 Edge 时本客户端不能完整归档（只直连 Edge 才完整）。Host 多设备统一归档未实现。
- **未做实时镜像录制（已取消 / 不实施，2026-12-16）**：PC 实时镜像不作为当前路线；无样本流、无推送、无实时归档；未改变 Edge 录制权威架构。PC 端当前路线为日志会话管理 + 归档 + Excel 导出（新需求待落盘/待集成）。
- **未实现服务端 Range/hash**：当前 Edge 无 Range/206/Content-Length/摘要（客户端已兼容并会在服务端补齐后自动利用）；在现状下断点续传退化为从头重下、`hash_verified` 恒为 `false`。第三轮已用 manifest `sha256` 做本地基线：能发现并修复已归档段的本地同长度篡改，但无法验证首次下载/首次传输（TOFU），也不能证明归档与当前板端原件一致。
- **下载限速/吞吐未改**：`app.py` 的 64KiB/0.125s（约 0.5 MiB/s 上限）按任务要求保持原样；本轮只把默认 `include_samples` 改为 `False` 以避免额外 samples JSONL。大段下载仍慢，未实现并发/更高速率，也没有用增大 `chunk_size` 绕过限速（服务端按 64KiB 分块 sleep）。
- **未实现活跃段强一致**：默认不归档 `.mcap.incomplete`；显式开启时是“写入中快照”，大小不严格校验、无服务端 hash 保障，可能包含未完成内容；每次开启都重新拉当前前缀，不按旧 manifest 基线跳过。
- **未实现增量细粒度**：events/samples 的跳过以“会话已结束 + `updated_at` 未变 + 本地完成 + 本地 SHA-256 仍等于 manifest 基线”为条件；会话一旦重新活跃或 `updated_at` 变化就整份重导；分页/快照不支持页级断点续传（仅整资源重试）；sessions 的 `from_ms/to_ms` 只过滤会话，不裁剪段/样本时间范围。
- **快照非事务**：对仍在录制的会话，`events.jsonl` / `samples.jsonl` 是多次分页 GET 的近似快照，期间新增的样本/事件不保证落在同一时间点；默认只归档已完成会话，且 PC 归档不替代 Edge 权威 MCAP。
- **未实现**：归档加密/静态数据保护、配额/保留/自动清理、去重（同段多副本/多设备）、压缩、并发下载、单写者文件锁、配置向导/密钥管理 UI、失败后的自动跳过清单、跨设备合并、params/stats 归档、MCP 只读查询/导出工具。
- **manifest 是本地信任锚**：没有签名/HMAC；能防误改、位翻转与普通本地篡改，不能防能同时改写 manifest 的恶意行为；manifest 被删除/摘要字段缺失会触发重下并重建 TOFU 基线。单写者假设下未加文件锁。
- **未验证**：Windows 符号链接用例在本机被跳过（权限不足）；`allow_insecure_http=True` 仅测试用途，绝不可用于真实 Edge；Host 侧“错误映射返回空列表”的陷阱无法由 `report.ok` 单独区分（需上层结合 `resolve_device_id` 或会话总数判断）；第三轮未在真实 E18/橙香派或 128MiB 级真实大文件上验证篡改检测与耗时，真实 Edge 契约测试仅用临时 demo Edge + 小合成 MCAP；无服务端摘要时的首次下载完整性（TOFU）无法由本模块证明。
- **契约漂移风险**：`app.py`/接口文档仍在演进；真实应用契约测试在运行时临时导入当前代码，若路由/字段变更会及时暴露，但它只覆盖本原型的只读路径（sessions/segments/samples/events/recordings）。本模块未固定或修改接口版本号。

## 8. 变更文件（第三轮审计修复）

- 修改 `gateway/smartcar_debug/history_sync.py`（约 1980 行，stdlib-only）：`_existing_info` / `download_segment` / `_download_attempt` / `_sync_session` / `_may_skip_snapshot` / `_save_manifest` 加入 manifest SHA-256 基线校验、`hash_source` / `manifest_hash_verified` / `report.integrity` / `manifest.integrity`；`include_samples` 默认 `False`。未改 `app.py` 限速。
- 修改 `tests/test_history_sync.py`（本次 45 项 unittest；含 mock HTTP、TLS、真实 Edge 应用契约测试；新增 `HistoryIntegrityRound3Tests` 7 项与 `test_download_without_any_digest_is_never_skipped`，并更新原有默认 samples/单段 skip 断言）。
- 修改 `docs/PC端历史同步设计.md`（本文件；第三轮语义、状态字段、吞吐限制、测试与边界）。
- 未修改 `app.py` / `history.py` / `mcp_tools.py` / 前端 / E18；未 Git commit，未重启板子或服务，未写 MCU；未在真实硬件上验证。
