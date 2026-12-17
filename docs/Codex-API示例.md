# Codex API 示例（SmartCarDebug 1.0.0）

> 2026-12-16 ｜ 给 Codex / VS Code 插件的**可运行 HTTP 示例**说明。  
> 示例代码：[examples/codex-api/quickstart.py](../examples/codex-api/quickstart.py)；使用入口：[examples/codex-api/README.md](../examples/codex-api/README.md)；权威接口清单：[Codex-后端接入清单.md](Codex-后端接入清单.md)。  
> 本文原按 0.4.3 工作树源码（`gateway/smartcar_debug/`）编写；**2026-12-16 17:3x 已同步当前 1.0.0**：`version` 为 `1.0.0`、`health.capabilities` 为 15 项（含 `annotations`）、MCP `tools/list` 19 个；HTTP 契约与本示例的 P0/P1 路径不变，v1.0 新增 `/api/v1/annotations` 见 [变量标注 HTTP 接入](变量标注HTTP接入.md) 与 [http_quickstart](../examples/annotations/http_quickstart.md)。**冲突时源码 > 清单 > 本文**；旧部署（含 0.4.3）可能缺少本轮 F1/F2/F7 修复或标注能力，必须按实际响应兜底。  
> **验证状态**：示例已在临时、本机回环的 Host/Edge demo（含自签 HTTPS + 测试 CA）和内存 stub 上跑通；**示例脚本没有在 Codex 插件中实跑，也没有在真机 E18、真实香橙派 Edge 或真实 Host↔Edge 部署上执行；没有执行真实写参数/Flash 操作**。发布后真机增量见 发布说明 §5.6（OrangePi 已装 v1.0.0 + hotfix、`annotations` 真机 HTTP 已验证、真实 RAM 写 + Flash 保存等，最终以 lead 汇总为准），不是本示例脚本的真机执行记录。本轮文档同步未改源码、测试、前端、`vscode-extension/`、`E18/`。

## 1. 目标、范围与选型

本示例回答两个问题：

1. **Codex 插件怎样用最少代码调用当前 1.0.0 的 HTTP API？**
2. **哪些字段/分支最容易出错，应该从哪里取、怎样刷新、哪些不能自动重试？**

选型：

- **直接对已运行的 Host/Edge 发 HTTP**，不在示例里 `create_app()`、不用 TestClient、不碰 SQLite。原因是 Codex 插件运行在另一个进程，最终也必须走 HTTP；`create_app` 只适合测试。
- 仅用 Python 标准库 `urllib`/`ssl`/`json`，无第三方依赖；`quickstart.py` 单文件即可复制。
- 默认 **dry-run**（不联网、只打印请求计划）；`--read-only` 只发 GET；所有可能改变目标状态的操作必须显式加 `--allow-write`。
- 不实现 `action=="write"`（写参数），不实现任何 Flash 写/擦除/恢复；`GET /flash` 只读网关账本。录制与重连是状态变更，受 `--allow-write` 保护。

`quickstart.py` 为覆盖 dry-run、输出与错误分支而写得较完整；接入插件时只需抄 `Gateway`、`build_workspace_command`、`send_replayable`、`show_history`/`history_var_keys` 等核心函数，不必整文件移植（见 §11）。

不在本示例范围：VOFA+ 启停（仅 Host 本机可选本地方案）、MCP（仅 stdio，没有 HTTP/SSE 端点）、`scheme_import/export`、LOG 服务、PC 镜像录制（**已取消 / 不实施，2026-12-16；PC 端当前改为日志会话管理/归档/Excel 导出，见 PC日志会话管理、[变量标注Excel导入导出](变量标注Excel导入导出.md)，新需求待落盘/待集成**）。

## 2. 启动与连接

### 2.1 Host 本机（A 路径）

Host 只允许监听回环（`127.0.0.1`/`::1`），本机回环调用**不需要 Bearer**；默认地址 `http://127.0.0.1:8765/api/v1`。不要把 Host 暴露到 LAN。

```powershell
python -m pip install .
python -m smartcar_debug --mode host --no-browser --data-dir ./_local/host
# 仅本地试跑可用 demo 设备：
python -m smartcar_debug --mode host --demo --no-browser --data-dir ./_local/host
```

真实串口的连接由 Web 工作台或 `GET /api/v1/ports` + `POST /api/v1/connect`（body：`stable_id`、`port`，可选 `baud`）完成；Codex 插件通常复用已有 Host 会话即可。`POST /connect` 是 `require_edit`，Host 本机回环可用；不要用它去连 Edge（Edge 只允许配置中明确指定的串口）。

### 2.2 直连 Edge（B 路径）

```powershell
python -m smartcar_debug --mode edge --config /etc/smartcar-debug/edge.toml --no-browser
```

- 地址：`https://<EDGE_IP>:8765/api/v1`；**所有请求都带** `Authorization: Bearer <原始 TOKEN>`（配置 `[pairing]` 存的是原始 token 的 SHA-256，发送的是原始 token）。
- 匿名 `GET /health` 会返回 `paired:false`，这不能说明 token 错；**带 Bearer 后 `paired==true` 才算 token 有效**。示例在 HTTPS Edge 上发现 `paired != true` 会直接退出并提示原因。
- Bearer 只在 **Edge + HTTPS** 生效；HTTP 回环 Edge demo 依赖 `require_local` 回退，仅本机开发可用，不能照搬到生产。
- 私有 CA/自签证书：用 `--ca-file <PEM>` 或 `SMARTCAR_CA_FILE`；示例不做证书校验关闭。`_local/pki` 之类真实部署材料不要复制进示例/仓库文档。

### 2.3 Host 加入远端车辆（C 路径，产生 `source=="remote"` 设备）

Host 本机 `POST /api/v1/edges`（`require_local`，Host 配置 `remote_ca` 需指向可信 CA）：

```jsonc
{
  "endpoint": "https://<EDGE_IP>:8765",
  "edge_id": "<EDGE_ID>",
  "alias": "<显示名>",
  "token": "<EDGE 原始 TOKEN>"
}
```

- 200 返回 Host snapshot + `connected_device:"edge-<sha256(edge_id)[:16]>"`；之后 `devices[*]` 出现 `source:"remote"`、`edge_revision` 非 null。
- 后续客户端用的 `device_id` 是 Host 的 `edge-…` key，**不是** Edge 内部 device id；Host 发给 Edge 前会换成 Edge 内部 id。
- token 禁止配 HTTP、地址限专用 LAN；不要硬编码密码/token。示例的 `--remote-default-route` 就是为已有远端设备的 Host 准备的。
- 示例 `quickstart.py` 不封装 `POST /edges`（避免把配网/凭据流程塞进只读示例）；本机试跑加入 Edge 的命令见 §12.2。

## 3. 最小调用清单（1.0.0 当前工作树）

| 用途 | 方法与路径（前缀 `/api/v1`） | 权限 | 示例位置 |
| --- | --- | --- | --- |
| 探活 | `GET /health` | 公开；Edge 需 Bearer 才 `paired:true` | `show_health` |
| 最新快照 | `GET /workspace` | 公开（GET） | `show_workspace` |
| 设备列表 | `GET /devices`；`GET /ports`（Host 本机） | `/ports` 本机 | — |
| 建/改/加载/删方案、组 | `POST /workspace`，`action` 见下 | `require_edit` | `run_write_demo`、`send_replayable` |
| 生效需求 | `GET /demand?device_id=<dev>` | 公开（GET） | `show_demand` |
| 最新值 | `GET /latest` | 公开（GET） | `show_latest` |
| 录制开始/停止 | `POST /workspace`，`action:"record_start"/"record_stop"` | `require_edit`；仅 Edge/远端代理 | `run_record_demo` |
| 历史列表/采样 | `GET /history/sessions`、`GET /history/samples`（另见 §8） | `require_edit` | `show_history` |
| 变量标注（人工） | `GET/PUT/DELETE /annotations...`、搜索/修订/恢复（另见标注文档） | `require_edit` | [变量标注 HTTP 接入](变量标注HTTP接入.md)、[http_quickstart](../examples/annotations/http_quickstart.md) |
| Flash 账本只读 | `GET /flash?device_id=<dev>`（= `/flash/records`） | `require_edit` | `show_flash` |
| 重连 | `POST /devices/{device_id}/reconnect` | `require_edit` | `run_reconnect` |
| Host 加入 Edge | `POST /edges` | Host 本机 `require_local` | 本文 §2.3（示例未封装） |

`quickstart.py` 还只读调用 `GET /indexes/{digest}` 作为“写演示没有现有组变量”时的回退（取活动索引前 2 个可读变量，见 §5.1）。

`health.capabilities` 固定 15 项（含 `annotations`），**只是 UI 提示位，不是权限或功能存在性证明**；其中没有 `history`、`mcp`、`mcp_write`。`version=="1.0.0"`（旧 `"0.4.3"` 同理）、`api_version==1` 也不是功能开关；历史可用性要实测 `GET /history/sessions`，标注可用性看 `capabilities` 含 `annotations` + 实际 `/annotations` 响应，MCP 用 `python -m smartcar_debug.mcp_server --check` / `tools/list`（当前 19 个工具；没有 HTTP MCP 端点）。VOFA 本机限制见清单 §3.5，本文不展开。

## 4. 三个版本字段（最容易翻车）

`POST /workspace` 的公共信封示例（示例按实际 `GET /workspace` 生成，不手填常量）：

```jsonc
{
  "workspace_id": "default",
  "client_id": "<进程内固定，1-100 字符>",
  "request_id": "<每个逻辑动作新 uuid；重试也换新>",
  "base_revision": 12,
  "device_id": "<Host devices[*].device_id / device_schemes 的键>",
  "session_id": "<devices[dev].session_id>",
  "edge_revision": 7,
  "action": "groups_apply",
  "scheme": "<方案名或 scheme_id 规则见下>",
  "base_groups_revision": 3,
  "groups": []
}
```

| 字段 | 从哪里取 | 何时必须 | 说明 |
| --- | --- | --- | --- |
| `base_revision` | Host 顶层 `workspace.revision`（int） | 所有非临时动作 | 必须相等否则 409 `工作区版本已更新`；`watch_temporary`/`watch_renew` 可旧但仍须 int。必须是 int，字符串/浮点不行 |
| `edge_revision` | `devices[remote].edge_revision`（int） | **仅远端设备** | Host 会把它作为 Edge 命令的 `base_revision`；缺失/过期 → 409 `车端方案版本已更新`。本机设备忽略且示例省略。**不能用 Edge 快照的 revision 填 `base_revision`** |
| `base_groups_revision` | `device_schemes[device_id].groups_revision`（int） | `groups_apply` | 本地设备与顶层 `groups_revision` 同源；**远端必须取设备视图（Edge 计数）**，不能用 Host 顶层 `groups_revision`。不匹配 → 409 `订阅组版本已更新`。字段可省略但不校验、后写覆盖前写；**永远显式带** |

补充：

- 请求字段名是 `base_groups_revision`（不是 `groups_revision`）；取值来自设备视图的 `groups_revision`。
- `request_id` 与 `client_id` 必填（1–100 字符）；缓存键 `(principal, client_id, request_id)`，只在同进程、已成功、**整个 body 完全相同**时命中；任何字段变化会 409 `请求 ID 已被另一个操作使用`。因此每次重试生成新 `request_id` 最简单。
- `session_id`：`select` 不需要；其余动作带上最安全。远端默认路由时 Host 会自动补 selected 当前会话（见 §6）；显式传错仍 409。`session_id` 不匹配本地 → 409 `设备连接已切换`，远端 → 409 `车辆会话或目标已切换`。
- 远端转发映射：`base_revision` 只在 Host 校验；`edge_revision` 变成 Edge 的 `base_revision`；`device_id` 换成 Edge 内部 id，返回时回填 Host key；`base_groups_revision`、`request_id`、`client_id` 原样转发。
- 本机设备（`source=="local"`）不要传 `edge_revision`（示例直接省略）；`device_id` 必须是 `devices[*].device_id` 中**真实存在**的 key。注意源码已知边界：`scheme_*` 显式传不存在的 `device_id` 时可能不报错而落到 Host 本地执行（P0 文档 §4.1 记录）；客户端先校验 key 存在（示例 `pick_device`/`device_by_id` 会检查）。

**实测对照（本机临时 HTTPS Edge + Host）**：远端 `scheme_create` 后 Host 顶层 `revision` 保持 `1` 不变，`edge_revision` 从 `0→1`；`scheme_load` 后 `2`；`groups_apply` 后 `edge_revision=3`。同一时段 Host 顶层 `groups_revision` 一直是 `0`（Host 本地计数），而 `device_schemes[remote].groups_revision` 从 `0→1`。这正说明三个字段不能互相替代。

## 5. 写演示：建方案 → 加载 → 组 → 需求/最新值

`quickstart.py --write-demo --allow-write` 的真实顺序（每一步都重新 `GET /workspace` 取最新令牌）：

```text
GET /workspace
scheme_create  {"action":"scheme_create","name":"<唯一新方案名>"}
GET /workspace
scheme_load    {"action":"scheme_load","name":"<唯一新方案名>"}
GET /workspace
groups_apply   {"action":"groups_apply","scheme":"<新方案名>","base_groups_revision":<device_schemes[dev].groups_revision>,
                "groups":[{"id":"grp_codex_demo","name":"Codex 示例组","enabled":true,
                           "variables":{"<32位hex key>":100},"log_sites":[]}]}
GET /workspace → GET /demand?device_id=<dev> → GET /latest
```

要点（结合 [workbench.py](../gateway/smartcar_debug/workbench.py) 的 `change`/`remote_change`/`apply_groups`）：

- `scheme_create` 只建定义、**不激活**；重名 409 `方案已存在`，不覆盖。本地新方案 id 在 `schemes[name].id`；远端的 `device_schemes[dev].names` 会出现新方案名，但 `active_id` 仍是旧活动方案；新方案被 `scheme_load` 激活后 `active_id` 才指向它。示例按名字 `scheme_load`/`groups_apply`，不依赖远端新方案 id。
- `scheme_load` 激活方案（`active_scheme=name`），把方案内 `watch/plots/favorites` 复制到顶层；在线本地设备按新方案重配，失败回滚并 422；远端 `scheme_*` 走 Edge，Host 本地 `schemes` 不变。
- 示例 `scheme_load` 与 `groups_apply` 用**方案名**寻址（`name` / `scheme`）：`scheme_load` 的 `name` 是兼容的按名引用（`scheme_id` 也可，若客户端从本地快照拿到了 id）；`groups_apply` 用 `scheme`（或 `scheme_id`），不传 `name`。远端 `device_schemes[dev].names` 只有名字、没有新方案的 id 映射，所以按名对本地/远端都更通用。
- `groups_apply` **整组替换** `(方案, 设备, 当前 build)` 的组：列表顺序即 `order`；≤32 组；删除组=提交不含它的列表；清空=`[]`；同设备其他 build 的组保留。`variables` 的 key 是稳定 32 位 hex（不是变量名），周期必须是 int 且 ≥ `devices[dev].min_period`、≤65535。未知 key 不被索引拦截，但需求里忽略；检查 `device_schemes[dev].unmatched`。`log_sites` 最多 48，格式 `file_key:line`。
- `groups_apply` 成功后 `groups_revision` 自增；若活动方案且设备 online 有索引，会写旧 `watch` 镜像并重配设备。整组校验/容量失败 → 422 且原子回滚，不落库/不改 revision/不改设备采样。
- 生效需求只看 `GET /demand?device_id=<dev>`：`variables[key].effective_period_ms` + `consumers[]`（`kind` 可为 `group`/`watch`/`plot`/`temporary`/`recording`/`vofa_wave`/`mcp`）；`watch` 只是旧镜像，不是真值。`GET /latest` 只含 online 设备，**没有变量级时间戳**；`devices[*].last_sample_age_ms` 是设备级新鲜度。

### 5.1 示例里 groups 从哪里来

`derive_demo_groups` 的优先级（执行真实写演示时会打印 `groups_source`）：

1. `SMARTCAR_DEMO_KEYS`（逗号分隔的 32 位小写 hex，1–32 个；周期 `SMARTCAR_DEMO_PERIOD_MS`，默认 100，或设备 `min_period` 更大时取 min_period）；
2. 当前活动方案中该设备 `device_schemes[dev].groups` 里**启用组**的变量（按 key 取最短周期）；不使用旧 `watch` 镜像作为需求真值；
3. 若没有启用组：读取 `devices[dev].active_index` 对应的 `GET /indexes/{digest}`，取前 2 个可读变量（周期 `max(min_period, 100)`）；
4. 仍没有：发送 `groups: []` 并警告——`groups_apply` 本身可成功，但不会产生新需求，`record_start` 会因无需求 422。

因此“最小可运行”的写演示不需要手工编造变量 key；要精确控制变量请设 `SMARTCAR_DEMO_KEYS`。组 id 固定 `grp_codex_demo`，只存在于**新建的示例方案**中。

### 5.2 副作用与清理

- 只在目标侧新建一个独立方案并切为活动方案；**不覆盖已有方案、不删除旧方案、不自动切回旧方案**。需要恢复时由操作者用 `scheme_load` 切回旧方案（本示例不自动执行）。
- 目标为远端时，动作发生在 Edge；Host 顶层 `schemes` 不变，`device_schemes[remote]` 才反映 Edge 的方案/组。
- `--allow-write` 是必须的显式授权；不加时示例不联网、直接退出码 2。

## 6. 远端 selected 默认路由（F2，当前修复行为）

源码 `workbench.py:change()` 对 `SCHEME_ACTIONS`（`scheme_save/create/copy/rename/load/delete`）在**未带 `device_id`** 且 `workspace.selected` 指向 `source=="remote"` 设备时，默认路由到该远端 Edge；`session_id` 可省，Host 自动补 selected 当前会话；**`edge_revision` 仍必须显式提供**（缺/旧 → 409 `车端方案版本已更新`）。`groups_apply` **不参与**默认路由，远端必须显式带 `device_id`（以及 `session_id`/`edge_revision`）。

**推荐**：像示例默认那样始终显式带 `device_id + session_id + edge_revision`。这样不依赖部署是否包含 F2，也避免排查困难。

示例额外提供 `--remote-default-route` 用于**演示**该行为：

- 只对 `scheme_create`/`scheme_load`，且仅当目标就是 `selected` 且 `source=="remote"` 时，省略 `device_id` 与 `session_id`；
- 仍显式带 `base_revision`、`edge_revision`；
- `groups_apply` 始终显式带齐。

请求对照（真实本机 HTTPS 测试中观察到的 body）：

```jsonc
// selected 为远端时（带 --remote-default-route）：scheme_create/scheme_load
{"workspace_id":"default","client_id":"codex-api-example","request_id":"<new>",
 "base_revision":1,"edge_revision":3,"action":"scheme_create","name":"<new scheme>"}

// groups_apply：永远显式
{"workspace_id":"default","client_id":"codex-api-example","request_id":"<new>",
 "base_revision":1,"device_id":"edge-<hash>","session_id":"<session>","edge_revision":5,
 "action":"groups_apply","scheme":"<new scheme>","base_groups_revision":1,"groups":[...]}
```

实测该流程：Host 顶层 `revision` 保持 `1`；`edge_revision` 依次 `3→4→5→6`；`device_schemes[remote].groups_revision` 从 `1→2`；Host 顶层 `groups_revision` 仍为 `0`。若默认路由条件不满足（selected 本地、目标不是 selected、或动作不是 `scheme_create`/`scheme_load`），示例退回显式信封。

## 7. 409 刷新、422 不重试与幂等

### 7.1 可重放 scheme/组操作的 409 骨架

示例 `send_replayable()`（[quickstart.py](../examples/codex-api/quickstart.py)）逻辑：

```python
for attempt in range(1, max_attempts + 1):
    snapshot = GET /workspace                    # 每次尝试都重新取快照
    body = build_workspace_command(snapshot, ...) # 重算 base/edge/base_groups + 新 request_id
    try:
        return POST /workspace(body)
    except ApiError as exc:
        if exc.status == 409 and exc.detail in 三种版本冲突 and attempt < max_attempts:
            sleep(retry_delay)                   # 给 Host 轮询 Edge 留时间（默认 0.5s）
            continue
        raise
```

- 三个可重试 detail：`工作区版本已更新`、`车端方案版本已更新`、`订阅组版本已更新`。
- **不要用 409 响应里的 `snapshot` 直接重发**：本地冲突的 snapshot 是冲突时最新快照；远端 Edge 409 的 snapshot 是 Host 当前完整快照，但 Host 后台轮询可能还没刷新，缓存的 `edge_revision`/`groups_revision` 仍可能是旧值。必须重新 `GET /workspace`；如果值还没变，等约 350–500 ms（Host 轮询周期约 0.35 s）重取再重试；示例默认 `--retry-delay 0.5`、`--max-attempts 3`。
- 方案重名（`方案已存在`）、`request_id` 复用（`请求 ID 已被另一个操作使用`）、会话/目标切换、控制权等 409 **不重试**，直接交 UI 展示。
- 旧部署（F1 修复前）可能把远端 workspace 的 Edge 409 降成 422+仅 detail；只有 detail 含 `版本已更新/请求 ID/控制权/已存在/会话` 等冲突语义时，才按冲突流程重新 GET 后重试一次；示例当前代码不自动重试 422，只在错误提示里说明这一旧部署兜底。

### 7.2 422 不自动重试

- 422 = 参数/组校验/容量/周期、找不到方案、请先选择方案、在线设备重配失败；远端 workspace 的 Edge 非 409 也都可能变成 422（detail 为 Edge detail 或 `Edge HTTP <code>`）。展示 `detail`，不要自动重试。
- 远端 workspace 的 422 可能是 Edge 内部错误，不要一律当“参数错”；检查 `detail` 和最新快照。
- `groups_apply`/`import` 的 422 保证未提交；可以修正后由用户重新发起（新 `request_id`）。

### 7.3 `request_id` 幂等语义

- 缓存仅在进程内、FIFO 256 条、只缓存成功响应；重启/多进程后丢失。
- 同 `request_id` + 完全相同 body 重发 → 返回缓存响应，不重复执行、不改 revision；缓存里的 snapshot 是成功当时的，可能已过时。
- 同 `request_id` + 任一字段变化（含补 `workspace_id`、改 revision）→ 409 `请求 ID 已被另一个操作使用`。
- 失败（409/422/网络错误）不占缓存；但推荐每次重试都换新 `request_id`（示例如此）。`write`、录制开始、不可逆动作不要自动重放；重试前用 `GET /workspace`/`GET /latest` 核对是否已生效。

### 7.4 录制相关的特殊处理

- `record_start` 有副作用：409 不自动重试（可能是版本冲突，也可能是会话/控制权问题）；示例只发一次，失败则提示重新读取 `recording` 状态后再决定。
- `record_stop` 是幂等收尾：在 `finally` 中发送；先用最新 `GET /workspace` 重算令牌；只对三类版本 409 刷新后重试（避免录制悬空），其他错误立即报出。示例最多 `--max-attempts` 次。

## 8. History：探测、`var_keys` 逗号、404/422

### 8.1 探测与请求

先只读探测（Host/Edge 均 `require_edit`；Edge 带 Bearer）：

```http
GET /api/v1/history/sessions?device_id=<dev>&page=1&page_size=5&order=desc
```

响应必须含 `sessions,total,page,page_size,has_more`；404/405 表示旧部署路由缺失/未接线（不要当空历史）；200 空结果才是真的没有匹配。空库/未知设备无匹配均为 200。

`samples` 示例请求（示例使用会话 `variables` 前 2 个 key，或 `SMARTCAR_HISTORY_VAR_KEYS`）：

```http
GET /api/v1/history/samples?device_id=<dev>&session_id=<sid>&page=1&page_size=200&order=asc&max_points=300&var_keys=<key1>,<key2>
```

- **多值参数是单个逗号字符串**：`var_keys=<key1>,<key2>`、`kinds=log,gap`。`urllib.parse.urlencode` 会把逗号编码成 `%2C`，服务端解码后仍是 `a,b`；不要用 `doseq=True`/重复 query key（`var_keys=a&var_keys=b`）——Edge 只保留最后一个。
- `max_points` 是**每个变量序列**上限（不是整个响应）；点数带 `downsampled/role`；`total` 是返回（可能下采样后）点数，`raw_total` 是原始匹配数。
- 大范围查询务必带 `session_id`/`var_key`/时间范围/`max_points`。`page_size` 上限：sessions 200、segments 500、samples 10000、events/params 1000。
- 时间：`source_us` 是 MCU 单调时间；`time_ms` 是估算墙钟。`time_estimated:true` 时不要拿 `time_ms` 做跨查询精确对比；严格排序/区间用 `source_us`。缺口 `gaps` 已按 `(session_id,var_key)` 合并去重，`gap_count/missing_samples` 是全量，`gaps` 最多 2000 条，截断看 `gaps_truncated`。
- 其他 History 路由：`/history/sessions/{session_id}`（只认 `device_id` 查询参数；`include_segments`/`recordings_dir` 不是 HTTP 参数）、`/history/segments`、`/history/events`、`/history/params`、`/history/stats`；均见清单 §3.2。`/recordings*` 只读 Host 本机录制目录，不代理远端。
- 远端经 Host 代理：Host 把 `device_id` 换成 Edge 内部 id，并回填响应**顶层** `device_id` 为 Host key；`sessions[*].device_id` 等嵌套字段仍是 Edge id（用 `session_id` 关联）。示例打印的是顶层/会话字段，不依赖嵌套 device_id。
- `sessions[*].variables` 是会话变量元数据列表（字段 `key` 等）；示例优先用它的前 2 个 key。会话刚生成且元数据为空时回退到当前设备启用组的 key；仍为空则不按变量过滤，只靠 `max_points` 限流。

### 8.2 状态码

| 情况 | HTTP | 示例/客户端动作 |
| --- | --- | --- |
| 未知 session（7 条 history 路由） | **404** | 显示“会话不存在”；不重试（示例错误探针用不存在的 `codex-missing-…` 验证） |
| 参数范围/枚举错误（`page=0`、`max_points=0`、`from_ms>to_ms`、`order/verify` 非法、`page_size=0` 等） | **422** | 展示 `detail`；不自动重试（示例错误探针用 `page=0` 验证） |
| 内部错误 | **500** | 通用错误；History 的 500 不伪装成 422，也不当空结果 |
| 远端 Edge 404/422/500（Host 代理） | 原样保留 | 保留 Edge `detail`；仅网络/超时 → 409；200 非 JSON → 502 |
| 空库/未知设备/无匹配 | 200 空结果 | 不是错误；`segments?verify=bogus` 空库例外为 200（有会话时 422） |
| 旧部署路由未接线 | 404/405 | 先探测再显示历史页；不要当“确实没有录制” |

**本机实测**：Edge demo 录制约 2 秒后 `GET /history/sessions` 返回 `total=1,status=completed,samples=42`；`GET /history/samples?...&var_keys=key1%2Ckey2&max_points=300` 返回 `total=42,raw_total=42,downsampled=false,time_estimated=false,has_more=false`。经 Host 代理的远端录制（40 samples）同样可查，Host 保留 404/422，顶层 device_id 回填为 Host key。示例的两个错误探针实际得到 404 `找不到录制会话：...` 与 422 `page 必须是 ≥1 的整数`。

## 9. 录制（只在 Edge）

- `Workbench.record()` 要求 `settings.mode=="edge"`；**Host 本机设备（含 demo-a）`record_start/record_stop` → 422 `录制只能在数据源所属的 Edge 操作`**。Host 选中 `source=="remote"` 的设备时，命令代理到 Edge（Host 自动替换 device_id）。**PC 实时镜像录制已取消 / 不实施（2026-12-16），不作为当前路线**（PC 端改为日志会话管理/归档/Excel 导出，见 PC日志会话管理、[变量标注Excel导入导出](变量标注Excel导入导出.md)，新需求待落盘/待集成）；Host 本机录制当前也没有入口，别做成 UI 承诺。
- 示例 `--record-demo` 检测：`mode=="host"` 且目标 `source!="remote"` → 打印原因并**跳过、不发请求**；直连 `mode=="edge"` 或 Host 上的 remote 设备才继续。
- 前提：设备 `online`、索引/固件就绪、`/demand.variables` 非空（组/watch/波形等）；否则 422（如 `录制前需确认固件与索引`、`先选择需要记录的 Watch 或波形`）。示例先查 `GET /demand`，空则停止。
- 示例序列：

```jsonc
// 1) 开始；用最新快照的 base_revision / device_id / session_id /（远端）edge_revision
{"action":"record_start", ...公共信封}
// 2) 成功返回 recorder.state()，不是 snapshot，不递增 revision：
//    active, device_id, session_id, segments, samples, dropped, remaining_bytes, reason,
//    gaps, events, origin, indexed, history_error, quota, quota_mode, ...（见清单 §3.2）
// 3) 等 --record-seconds（示例默认 2.0，限制 0.5–10）
// 4) 停止；停止原因："用户停止"
{"action":"record_stop", ...最新公共信封}
```

- `origin` 当前恒为 `"manual"`；`recording.capabilities` 不存在；不要靠 `origin=="auto"` 或能力字段判断录制。远端返回的 `device_id` 回填 Host key；`snapshot.recording` 选中远端时取 Edge 的 recording。
- 录制数据在 Edge；历史查询从 sessions 列表取 `session_id`。`record_stop` 成功只表示停止请求已受理，writer 线程可能仍在收尾；示例随后最多轮询约 5 秒 `GET /history/sessions?...&session_id=...` 直到 `status != "recording"`；不再依赖 `/recordings` 下载远端录制（`/recordings*` 不代理远端）。
- 实测：Edge demo 录制 2 秒得到 42 samples/1 segment，`record_start` 返回 `recorder.state()`（`session_id=...`），停止后历史 `status=completed,duration_ms=2184`；Host 代理 remote 录制得到 40 samples/duration_ms=2139，历史经 Host 可查。均为模拟设备，不代表真机。

## 10. 重连与 Flash 只读

### 10.1 重连

`POST /api/v1/devices/{device_id}/reconnect`（`require_edit`；body 可空或 `{"session_id":"<devices[dev].session_id>"}`；`device_id` 是 Host key/稳定设备标识，不是 COM 号）：

| 目标 | 行为 |
| --- | --- |
| Host 本地串口 | 按已知 `serial_paths[key]` 重枚举并校验 `stable_id`；成功 200（`state` 通常 `online`）；无已知路径/端口消失/不唯一/变成另一台 → 422。Host 忽略 body `session_id` |
| Edge 直连 | body `session_id` 非空且不匹配 → 409 `设备会话已切换`；否则 `recover_managed()`；demo 或未配置 `serial_port` → 422 `当前网关没有由配置管理的 Edge 串口` |
| 远端车辆（Host 代理） | Host 用当前会话调 Edge `managed/recover` 再 `refresh()`；成功 200；远端标识未建立、Edge 错误/不可达/超时、recover 后 refresh 失败 → 409；未知设备 → 404；非法 JSON → 422 |

- 成功响应：`{device_id,state,paused,retry_at,last_error,managed,handshake,snapshot}`；`handshake` 含 `protocol,build_id,slots,min_period,param_flash,image,transport`；`snapshot` 是重连后 Host 快照，可直接刷新版本。
- 重连只重建会话/订阅，**不回放未确认写**；旧会话临时 watch 不参与新会话。409 **不是**版本冲突重试场景，示例不自动重连/不循环暴力调用；失败后 `GET /workspace` 读 `state/paused/retry_at/last_error` 如实展示。
- 示例 `--reconnect --allow-write` 用最新快照发一次；本机 demo 观察：Host 本地 demo → 422（无已知串口路径），远端 demo Edge → 409（未配置托管串口），均按错误分支退出、未重试。真实重连时序仍未验证。

### 10.2 Flash 只读

- `GET /api/v1/flash?device_id=<dev>`（=`GET /api/v1/flash/records?device_id=<dev>`；省略 device_id 取 selected）；`require_edit`；未知设备 404；远端经 Host 代理，不可达/Edge 错误 → 409，响应附 `source:"edge"`，`device_id` 回填 Host key。
- 响应：`device_id, build_id, boot_id, supported, records[]`；记录字段含 `device_id,build_id,var_key,name,value,current_value,result,state,confirmed_at,boot_id,writer,request_id` 等。
- `supported` = 设备 `FEATURE_PARAM_FLASH` 能力位；`records` 是**网关账本**（每 `(device,build,var_key)` 仅最近一次已确认保存），不是 MCU Flash 内容清单。`state` 只有 `verified_this_boot`（记录 boot_id == 当前 boot_id 且均非空）与 `last_confirmed`（其他，含重启后）；**两者都不是“车端本次读回核验”**。`value` 是保存时确认值，`current_value` 取当前 RAM 最新采样（无样本/非有限为 null），不要互推。
- **没有** Flash 枚举/删除/恢复/擦除/批量恢复/切方案自动擦写接口；`/flash` 只读，不要 PUT/POST。示例只发 `GET /flash`，不发送任何 Flash 写请求。`supported=false` 时仍可能有历史账本记录，别把账本当可用开关。

## 11. 对接 Codex / VS Code 插件（不覆盖 `vscode-extension/`）

**本轮没有修改、编译或运行 `vscode-extension/`；以下是对接建议，不是已完成插件改动。** 示例目录是独立可运行参考，不会被扩展打包器自动包含。

建议由插件 owner 在插件分支按以下落地：

1. **保留现有插件能力**：Host 启动/复用、串口连接、WebView、已有命令与打包流程不要被示例覆盖；先将 `quickstart.py --read-only` 作为诊断命令/脚本跑通，再逐段移植。
2. **抽一个 HTTP 客户端模块**：移植 `Gateway`（超时、TLS CA、JSON/Bearer、`ApiError` 保留 status/detail/payload、非 JSON 检测）。不要把 token 写进日志/遥测/命令行。
3. **统一快照与令牌**：所有写操作前 `GET /workspace`（或使用 WebSocket/刷新得到的同版本快照）；用 `build_workspace_command` 的规则生成 body；远端必须带 `edge_revision`，`groups_apply` 必须带 `base_groups_revision`（设备视图）；409 后重新取快照重算，不要直接复用旧 body/旧 request_id。
4. 用 `device_schemes[dev].groups` 读取共享分组，通过 `groups_apply` 提交完整分组，用 `/demand` 核对生效需求。
5. **远端与默认路由**：优先显式 `device_id + session_id + edge_revision`；F2 默认路由可作为旧调用兜底，但 `groups_apply` 永远显式。检查 `workspace.selected` 与 `devices[remote].source`；不要传 Edge 内部 id 给 Host。
6. **错误 UX**：409 按 §7 分支（版本冲突才刷新重试；重名/幂等键/会话切换展示原因）；422 不自动重试；History 404 显示“会话不存在”，422 展示详情，500 通用错误；403 检查 HTTPS/Bearer/Origin/角色；不要用 capabilities 当权限或历史存在性。
7. **写与录制**：优先只读接入；写参数/Flash 保持用户授权、明确二次确认；Host 本机录制不提供入口；录制目标只能是 Edge 或 Host 的 remote 设备；`scheme_load`/`groups_apply` 会真实重配在线设备，UI 要提示影响。
8. **兼容层**：旧部署（含 0.4.3）可能无 P1 历史/F1/F2/F7 修复或标注能力；按实际响应探测（history 路由、`annotations` 能力/`/annotations` 响应、`version`、`scheme_load` 返回等），不要假设所有 1.0.0 或 0.4.3 行为一致；`capabilities` 固定 15 项（含 `annotations`）不含 history/mcp。

若插件目前只支持本机 Host：先以 `--read-only`/`--write-demo` 对接出快照、方案、组、需求，再逐步加远端与录制；不要为接入而重写现有 `vscode-extension/` 的 UI 架构。更多后端事实以 [Codex-后端接入清单.md](Codex-后端接入清单.md)、[后端-P0 接口说明](后端-P0-接口说明.md)、[后端-P1 接口说明](后端-P1-接口说明.md) 为准。

## 12. 验证记录（截至 2026-12-16）

### 12.1 已执行

所有服务都在**临时数据目录 + 本机回环**上运行，使用仓库当前工作树源码；未写仓库 `_local` 生产数据、未连接硬件、未改源码。测试完即停。

1. **语法与 dry-run**：`python -m py_compile examples/codex-api/quickstart.py` 通过；默认 dry-run 与 `--dry-run --write-demo --remote-default-route` 输出完整请求计划；`--write-demo` 未带 `--allow-write` 退出码 2 且无网络请求。
2. **Host demo（本地 mock 设备）**：
   - `--read-only`：health/workspace/demand/latest/flash/history 全流程；History 404/422 探针分别得到 404 `找不到录制会话：...`、422 `page 必须是 ≥1 的整数`。
   - `--write-demo --allow-write`：workspace revision `0→1→2→3`、groups_revision `0→1`、`demand.variables=2`、`latest` 有 2 个值；groups_apply 后新方案为活动方案。
   - `--record-demo --allow-write`：Host + 本地设备按预期跳过、不发 POST。
   - `--reconnect --allow-write`：Host 本地 demo 返回 422（无已知串口路径），退出码 1，不重试。
3. **Edge demo（回环 HTTP，本机开发回退）**：`--write-demo` 成功；`--record-demo` 录制约 2 秒（42 samples/1 segment，`completed`）；`--read-only` 查回 sessions 与 samples（`total=42`）。
4. **临时自签 HTTPS Edge + Host 加入**：openssl 生成临时 CA/服务器证书（SAN `IP:127.0.0.1`，测试 CA 仅存临时目录），Host 配置 `remote_ca`，`POST /api/v1/edges` 成功；`devices[remote].source=="remote"`。
   - 直连 Edge 的 HTTPS+Bearer 只读：`paired=true`、全流程通过；无 token 时 `paired=false`，示例按提示退出（exit 1）。
   - Host 代理远端设备：`--read-only`（含 History 404/422）通过；`--write-demo`（显式信封）成功；`--write-demo --remote-default-route` 成功（`scheme_create/load` body 省略 `device_id/session_id`，`groups_apply` 显式带齐）；`--record-demo` 成功（Host 代理，40 samples，历史经 Host 可查）；远端 demo `--reconnect` 返回 409、不重试。
5. **内存 stub（quickstart 函数级）**：`send_replayable` 在三类版本 409 下重新取快照、重算 `base_revision/edge_revision/base_groups_revision`、每次新 `request_id`（5 次 5 个不同值）；F2 下 `scheme_create/scheme_load` 省略 `device_id/session_id` 而 `edge_revision` 仍显式；`groups_apply` 始终显式；422 不重试；方案重名 409 不重试。

### 12.2 复跑命令（示例）

```powershell
# 仅作示例；实际请用你的 Python 3.11+ 与运行中的网关
$env:SMARTCAR_API = 'http://127.0.0.1:8765/api/v1'
python examples/codex-api/quickstart.py
python examples/codex-api/quickstart.py --read-only
python examples/codex-api/quickstart.py --write-demo --allow-write
python examples/codex-api/quickstart.py --record-demo --allow-write   # 仅 Edge / Host remote
python examples/codex-api/quickstart.py --reconnect --allow-write

# 让 Host 加入 Edge（临时本机测试用的 body 形状；token 从密钥处读取，勿写死）
$body = @{
  endpoint = 'https://<EDGE_IP>:8765'
  edge_id  = '<EDGE_ID>'
  alias    = '<ALIAS>'
  token    = (Get-Content '<TOKEN_FILE>' -Raw).Trim()
} | ConvertTo-Json -Compress
Invoke-RestMethod -Method Post -Uri 'http://127.0.0.1:8765/api/v1/edges' -ContentType 'application/json' -Body $body
```

### 12.3 未验证 / 不要写成已验证

- **未在 Codex 插件中实跑**；未修改 `vscode-extension/`，也未验证插件 UI/TypeScript 实现。
- 未连接真实 E18 板卡、真实香橙派 Edge、真实 HTTPS 部署的 Host↔Edge；所有“成功”均来自模拟设备/临时本机自签 HTTPS，不代表现场。
- 未执行真实写参数（`action=="write"`）、Flash 写/擦除/恢复；示例也没有实现这些。
- 未对真实 Edge 409 的 350–500 ms 轮询时序做压测；默认 `--retry-delay 0.5` 是保守值。
- 未验证旧部署（无 P1 History、F1/F2/F7 修复前）的实际响应；示例按实际状态码分支并提示旧部署兜底。

## 13. 相关文件

- 示例与使用说明：[examples/codex-api/quickstart.py](../examples/codex-api/quickstart.py)、[examples/codex-api/README.md](../examples/codex-api/README.md)
- 接入清单：[docs/Codex-后端接入清单.md](Codex-后端接入清单.md)
- 接口说明：[docs/后端-P0-接口说明.md](后端-P0-接口说明.md)、[docs/后端-P1-接口说明.md](后端-P1-接口说明.md)、[docs/后端-P2-接口说明.md](后端-P2-接口说明.md)
- 源码依据：[gateway/smartcar_debug/app.py](../gateway/smartcar_debug/app.py)、[workbench.py](../gateway/smartcar_debug/workbench.py)、[schemes.py](../gateway/smartcar_debug/schemes.py)、[history.py](../gateway/smartcar_debug/history.py)、[remote.py](../gateway/smartcar_debug/remote.py)
