# Codex 后端接入最短清单

> 2026-12-16（14:5x 变量标注 v1.0 同步）｜ SmartCarDebug-E18 ｜ 给 Codex（VS Code 插件）的**最短可用**接入备忘。  
> 依据：当前工作树源码（`gateway/smartcar_debug/`）、API 契约审计（02:17；其中 F1/F2/F7 已有后续修复）、第三轮审计（用户直接提供，无落盘报告）、已同步的 [P0](后端-P0-接口说明.md)/[P1](后端-P1-接口说明.md)/[P2](后端-P2-接口说明.md)（v1.0.0 + 17:3x 发布后状态）与 [E2E_Host_Edge](E2E_Host_Edge.md)。冲突时 **源码 > 审计 > 文档**；旧部署可能没有本轮修复，必须按实际响应兜底。  
> 标记：**✅ 当前工作树已验证**（源码核对 + TestClient / 临时目录 / 模拟设备 / 内存 stub；真机项单独写“真机”）；**🧪 待真机 / 真实 Edge / 待 Codex 验证**；**⚠️ 当前边界，别踩**。

> **2026-12-16 04:1x 第三轮审计同步**：① 真机 E2E 已覆盖真实 HTTPS Host→Edge→E18 的加入 Edge、只读历史（多变量）与 4 秒短录制（§7）；MCP 外部客户端/真实参数写入仍未验证。② 时间区间反转在 `sessions`/`events`/`params`/`samples`/`stats`/`segments` 统一 422（`history-validation` 已落地；`segments` 的 from/to 4 参数已由 lead 接线并本地 HTTP 实测）；`sessions`/`params` 不支持 `from_us/to_us`（§4.1）。③ 第三轮修复状态：变量级 per-key 新鲜度、MCP 撤权窗口收窄/审计账本、低磁盘、`history_sync` 完整性、E2E 归属守卫、未知 `device_id`/跨 build 组数已落地（见 §6/§7）；**History 大查询阻塞事件循环未修**；MCP 经真实 Edge/真机写入与 409 真机时序未验证，未验证前不要按“真机已解决”接入。独立边界回归见 第三轮修复验收（21 项）。

> **2026-12-16 14:5x 变量标注 v1.0 同步（人工标注优先；AI 完全延期）**：① 变量标注 HTTP 已接入主 app（`app.py` 的 `lifespan` 创建共享 `app.state.annotations = VariableAnnotations(store)` 并 `include_router(create_annotation_router(...))`）；`health.capabilities` 已含 `"annotations"`（共 **15 项**，见 §1.2）。② **v1.0 正式交付人工标注**：普通用户通过**工作台前端或 HTTP** 独立完成创建/编辑/中文搜索/标签/`var_key`/冲突 409/`force` 弹窗确认后发送/删除/修订与恢复，**不需要 Codex、MCP 或任何模型**；标注是上位机侧元数据（按 `(build_id, var_key)` 存于网关自己的 SQLite），不是录制快照、不下发设备、不改变采样/订阅/录制/参数写入。③ 权限统一复用现有 `require_edit`（无独立只读 token/角色、无 force 令牌、无独立写入开关、无限流配额/独立审计、无额外 Origin/CSRF）；单一权威 DB，**不做 Host↔Edge 标注同步/代理**。④ MCP 仅额外注册 3 个**只读/不落库**标注工具（开发者可选通道；写工具不注册）；`/suggestions` 候选接口保留但属**可选**，不依赖 Codex/模型。⑤ **v1.1 延后**（v1.0 不含，勿按已上线验收）：数组/结构体批量、跨固件继承、标签管理增强、导入导出/团队共享/Excel、波形图例、AI 模型 API 配置、Codex 客户端集成。⑥ 最短用法见 **§3.6**、可复制示例见 [examples/annotations/http_quickstart.md](../examples/annotations/http_quickstart.md)，完整契约见 [变量标注HTTP接入.md](变量标注HTTP接入.md)、[变量标注MCP接入.md](变量标注MCP接入.md)。

> **2026-12-16 18:38 f475 烧录后同步（v1.0.0 + hotfix）**：网关/Edge 版本为 **1.0.0**；`health.capabilities` **15 项**（含 `annotations`），MCP `tools/list` **19 个**（旧 16 + 3 个只读标注，写工具不注册）。**发布后真机状态**：OrangePi 已安装 v1.0.0 并部署 orphan-recovery hotfix；`annotations` 真机 HTTP 已验证；一次真实 abrupt Edge reboot 后遗留的 orphan 历史会话已由 hotfix 标记 `incomplete`（`History.reconcile_orphaned_sessions()`，见 发布说明 §4.1）。**旧 build `a7f996…` 时代真实测试**（`_local/audit/hw-round3-validation.md`）：10 分钟长录 605.193 s / 12102 samples / 0 drop / 0 gap / 11 完整段（MCAP 835,481 B，session `1573b349…` completed）；RAM 写 `test_instance.y=123456` 成功、随后写回 10 并 PERSIST 保存成功（`flash=saved`，Flash 账本 verified_this_boot）；3 种 USB 层复位均未复位 MCU（`boot_id=000087b2da5b9aad` 未变），**旧 build 的 Flash 冷启动恢复未证明**。**f475 已于 18:38 受控烧录并运行、Edge 已绑定 `43d6…`**（`f475187b…/c13d19ff…/43d6cb3f…`、6861 变量；仅写 `0x70000000..0x70016800`、未整片擦除；备份在 `_local/firmware-f475/`；旧 `a7f996…` 参数被跳过，`test_instance.y` 默认 2（旧参数扇区已被新 PERSIST 覆盖）；旧索引 `a046…` 保留未绑定）。新 build 除烧录/读回/握手/绑定/日志目录导入（`sites=1`，`user/src/main.c:50`）外，`f475-postflash` 报告（`_local/audit/f475-postflash-validation.md`，19:14 定稿）记录：两次 nRESET 硬件复位后 Flash 恢复 123456 / 默认 2、LOG 16 条、5 s/90 s 新 build 录制 0 drop/0 gap 均通过；报告未覆盖的 10 分钟长录、断电/看门狗、Host 远端等仍待验证，最终验收以 lead 汇总为准。`E18/tmp` 的 188 个 `.o` 仍为 18:23 f07f 重建状态（`E18/out` 是 canonical c13d）——不要无 `-r` 增量构建，否则会再次覆盖 `E18/out`。当前全量复跑 **964 tests / OK（skipped=2）/ 185.978s**（`_local/docs-caps/python-full.log`，以实际复跑为准）；发布时基线 961 tests。`dist/release-v1.0.0/` 是发布时（16:19）快照、不含 hotfix；hotfix 重建 Edge 包在 `dist/edge/smartcar-edge-1.0.0.tar.gz`（SHA-256 `2994f497…`）；hotfix 包与最新文档以仓库为准。

## 0. 最短路径（照这个顺序做）

1. **探活** `GET {base}/api/v1/health`：`service=="smartcar-debug"`、`api_version==1`、`mcu_handshake=="v2-direct"`、`mode` 为 `host`/`edge`；记下 `capabilities`。直连 Edge 必须带 Bearer，`paired==true` 才算 token 有效。
2. **取快照** `GET /api/v1/workspace`：只信 `revision`、`selected`、`active_scheme`、`devices[*]`、`device_schemes[*]`、`recording`。远端设备的方案/组状态看 `device_schemes[remote]`，不是 Host 顶层 `schemes`。
3. **探测功能**：历史用 `GET /api/v1/history/sessions?page=1&page_size=1`（200 且含 `sessions/total/page/page_size/has_more` 才显示历史）；MCP 用 `python -m smartcar_debug.mcp_server --check`；VOFA 只在 Host 本机、选中本地设备时可用。
4. **建/切方案**：`scheme_create` → `scheme_load` → `groups_apply`（带 `base_groups_revision`）→ `GET /api/v1/demand?device_id=…` 看生效周期与 `consumers`。**不要用 `watch` 镜像当生效需求**。
5. **录制**只发生在数据源所属 Edge：Host 上仅 `devices[dev].source=="remote"` 可 `record_start`/`record_stop`（Host 自动代理到 Edge）；Host 本机设备会 422。停后查 `/api/v1/history/*`。
6. **重连** `POST /api/v1/devices/{device_id}/reconnect`；**Flash 只读** `GET /api/v1/flash`；**VOFA** 仅 Host 选中本地设备可启动，远端只读 `device_schemes[dev].vofa`。
7. 任何 **409** → 重新 `GET /workspace` 重算令牌再试；**远端 409 后立即 GET 可能仍是旧 `edge_revision`**（Host 约 350 ms 后台轮询，失败请求不 refresh），等约 0.35–0.5 s 或重取到变化后再试（§4.4）；**422 不自动重试**；**`request_id` 每个逻辑动作新生成**，只有“同 body 原样重发”才复用。
8. **变量标注（v1.0 人工标注，独立功能，不依赖方案/录制/设备）**：`GET /api/v1/health` 看 `capabilities` 含 `annotations` → `GET /api/v1/annotations?limit=1` 探测（200 且含 `items/total/limit/offset/has_more`）→ `PUT /api/v1/annotations/{build_id}/{var_key}` 新建（`expected_revision:0`）、编辑带当前 `revision`、409 按 `code` 处理；普通用户直接在前端面板点「标注」编辑。**不需要 Codex/MCP/模型**。标注的 409 不是 workspace 冲突，不要刷新 `/workspace`。完整最短用法见 §3.6。

**最容易翻车的 8 件事**：① 远端令牌取错（§2）；② 远端 `scheme_*`/`groups_*` 漏 `device_id`/`session_id`/`edge_revision`；③ 把顶层 `workspace.groups_revision` 当远端组版本；④ 把 `watch` 当需求真值；⑤ 把 `scheme_save` 当复制；⑥ 把 capabilities 当开关；⑦ 以为 Host 本机可录制、PC 可镜像录制或 MCP 有 HTTP（§6；**PC 镜像录制已取消/不实施，不作为当前路线；PC 端改为日志会话管理/归档/Excel 导出，见 PC日志会话管理、[变量标注Excel导入导出](变量标注Excel导入导出.md)，新需求待落盘/待集成**）；⑧ 把标注的 409 当 workspace 版本冲突、自动发送 `force:true`，或把 AI 候选/导入导出/批量等当成 v1.0 主流程（§3.6、§6）。

## 1. 启动与连接

### 1.1 三种连接

| 场景 | 启动 / 入口 | 要点 | 状态 |
| --- | --- | --- | --- |
| Host 本机 | `python -m smartcar_debug --mode host --no-browser [--config _local/host.toml]`；默认 `http://127.0.0.1:8765` | `listen` 只允许 `127.0.0.1`/`::1`（`Settings` 拒绝非回环）。本机回环调用无需 Bearer；若带 `Origin` 必须恰为 `http://127.0.0.1:8765`，否则 403。不要把 Host 暴露到 LAN。C 路径需在 Host 配 `remote_ca`。 | ✅ 自动化 + 源码 |
| Edge 车端 | `python -m smartcar_debug --mode edge --config /etc/smartcar-debug/edge.toml --no-browser`；LAN `https://<EDGE_IP>:8765` | `[pairing]` 存**原始 token 的 SHA-256**（64 位小写 hex）；客户端发送 `Authorization: Bearer <原始 TOKEN>`（不是 hash）。Bearer 只在 **Edge + HTTPS** 生效；匿名 `GET /health` 会显示 `paired:false`，不能据此判断 token 错。 | 源码/权限 ✅；真实 HTTPS 配对/直连真机 ✅（E2E §4，03:0x；香橙派服务实跑）；正式证书轮换/未授权写入 🧪 |
| Host 加入远端车（C 路径） | Host 本机 `POST /api/v1/edges`，body `{"endpoint":"https://<EDGE_IP>:8765","edge_id":"car-01","alias":"一号车","token":"<原始 TOKEN>"}` | 200 返回 Host snapshot + `connected_device:"edge-<sha256(edge_id)[:16]>"`；之后 `devices[*]` 出现 `source:"remote"`、`edge_revision` 非 null。`device_id` 用这个 `edge-…` Host key；发给 Edge 前 Host 会自动换成 Edge 内部 device_id。token 禁止配 HTTP、地址限专用 LAN。 | 源码/单测 ✅；真实 Host↔Edge HTTPS（TLS/CA/Bearer/加入）真机 ✅（E2E §4，03:0x）；真实 Edge 409 注入/重试时序 🧪 |

探活（直连 Edge 的所有请求都加 `Authorization: Bearer <TOKEN>`）：

```text
GET http://127.0.0.1:8765/api/v1/health
GET https://<EDGE_IP>:8765/api/v1/health      -H "Authorization: Bearer <TOKEN>"
```

- `health` 要核对的字段：`service`、`api_version`、`mode`、`edge_id`、`demo`、`paired`、`mcu_handshake=="v2-direct"`、`capabilities`。
- `GET /workspace` 返回 `type:"snapshot"`、`instance_id`、`workspace_id:"default"`、`revision`、`selected`、`active_scheme`（当前总为 key，值可为 `null`）、`groups_revision`、`watch`、`plots`、`favorites`、`vofa`、`schemes`、`device_schemes`、`devices`、`recording`、`managed`。
- `version=="1.0.0"`（旧部署可能仍是 `0.4.3`）、`api_version==1` 只是包/大版本，**不是功能开关**。同一个 1.0.0 也可以对应发布包与发布后 hotfix，或不同部署/构建（没有 P1 历史路由、没有 MCP、没有 F1/F2/F7 修复等）；`0.4.3` 旧部署同理。要探测：`GET /history/sessions?page=1&page_size=1`、`GET /logs?device_id=…`、`mcp_server --check` / `tools/list`。

### 1.2 capabilities 15 项与真实 gating

`health.capabilities` 固定 **15 项**（二选一算一项）：`indexes`、`mock` 或 `serial`、`workbench`、`workspace` 或 `vehicle`、`schemes`、`groups`、`demand`、`flash_records`、`scheme_export`、`scheme_import`、`reconnect`、`vofa_selection`、`managed_recover`、`log_groups`、**`annotations`**。**不含 `history`、`mcp`、`mcp_write`**。

**它只是置灰/选路径的提示，不是严格 gating；不要把它当权限或存在性证明。**

| 声明 / 现象 | 当前真实行为（✅ 源码/审计） | Codex 要做 |
| --- | --- | --- |
| `log_groups` 恒在 | `SMARTCAR_LOGS=0` 时不装载 `/logs`：`GET /logs`→404、`POST /logs`→405；且还需目录/站点已导入 | `GET /logs` 失败时提示“网关未启用日志服务/无目录”，并看 `supported`、`sites`，不能只看能力名 |
| `gateway_wave:true` | Edge 的 `GET /vofa` 也是 `true`，但 `POST /vofa`→403；Host 选中远端时它仍为 `true`，`POST /vofa start`→422 `在车辆所属 Edge 上修改订阅` | 仅 `mode=="host"` 且选中 `source=="local"` 才给 start；详见 §3.5 |
| `flash_records` | 网关级能力；设备能否保存看 `devices[*].param_flash` 和 `/flash.supported`；`/flash` 只是账本 | 用 `supported` + `param_flash` 置灰，不用能力名兜底 |
| `reconnect` | 网关级能力；Edge demo/未配置托管串口→422；远端 Edge 错误→409 | 按设备 `source`/`online` 和实际响应显示，不把 422 当“没这个功能” |
| `annotations`（v1.0 新增） | 当前进程已挂载标注 HTTP 路由的提示（主 app 已接线；14:5x 实测发布 15 项、含本项）。**只是路由存在提示，不是权限或数据存在性证明**；读/写都走现有 `require_edit`，本机 `"local"`、配对为配对名 | 200 才显示标注入口；`GET /annotations` 失败时提示“当前网关不支持变量标注/未接线”，不影响其它功能；见 §3.6 |
| `history` / `mcp` 缺失 | 功能存在与否不能用能力名判断；15 项里没有它们 | 实测路由 / `--check` / `tools/list`；见 §1.3 |

### 1.3 只读探测清单

| 探测 | 结论 |
| --- | --- |
| `GET /api/v1/health` | 基础连通、角色、配对、`capabilities` |
| `GET /api/v1/workspace` | 必须含 `revision`/`selected`/`schemes`/`device_schemes`/`devices`；否则不要进入编辑 |
| `GET /api/v1/history/sessions?page=1&page_size=1` | 200 且有 `sessions,total,page,page_size,has_more` → 历史可用；404/405 → 未接线/路径不同；注意 Host 本机与 Edge 都要 `require_edit`（Edge 带 Bearer） |
| `GET /api/v1/logs?device_id=<dev>` | 200 → 日志服务已启用；404/405 → 未启用/未装载 |
| `GET /api/v1/vofa` | 仅 Host 本机允许；200 只代表 Host 本机状态，不代表 Edge/远端可启动 |
| `GET /api/v1/annotations?limit=1` | 200 且含 `items,total,limit,offset,has_more` → **标注 HTTP 已接入**；404/405 → 未接线/旧部署；403 → 未配对/跨源；空库是 200 `items:[]`。单条 404（`标注不存在`）只表示该 key 当前没有标注，不代表未接线 |
| `python -m smartcar_debug.mcp_server --check --base-url <url>` | MCP 可用性自检（仅 `smartcar_status`）；或 MCP `tools/list` 看 **19 个工具**（旧 16 + 标注只读 3 个；v1.0 已接入，`--check` 不打开标注库）。**没有 HTTP MCP 端点**；标注写工具不注册 |

## 2. 必传字段与三个版本令牌

### 2.1 `POST /api/v1/workspace` 信封

| 字段 | 取值 | 说明 |
| --- | --- | --- |
| `workspace_id` | 省略即 `"default"` | 其他值 → 422 `找不到工作区` |
| `request_id` | str 1–100，必填 | 每个逻辑动作新生成；幂等规则见 §4.3 |
| `client_id` | str 1–100，必填 | 插件实例级固定；参与幂等键 |
| `base_revision` | int = Host `workspace.revision` | 非临时动作必须相等，否则 409 `工作区版本已更新`；必须是 int（字符串/浮点不行）。`watch_temporary`/`watch_renew` 可旧但必须 int |
| `action` | str | 见 §3 / §5 |
| `device_id` | Host 设备 key（`devices[*].device_id`，即 `device_schemes` 的键） | 远端设备用 Host 的 `edge-…` key，**不是** Edge 内部 id。`scheme_*` 省略且 `selected` 是远端时默认路由到该 Edge（F2 已修）；**显式未知/非字符串 `device_id` → 422 `找不到设备`（第三轮已修，不再本地 200；不写本机、不调 Edge）**；`groups_apply` 等不参与默认路由；**建议始终显式带存在的 key** |
| `session_id` | `devices[dev].session_id` | 不匹配：本机 409 `设备连接已切换`，远端 409 `车辆会话或目标已切换`。`select` 不需要；其余动作总是带上最安全。`scheme_*` 默认路由且省略时 Host 会补 selected 远端会话；显式传错仍 409 |
| `edge_revision` | **仅远端设备**：int = `devices[remote].edge_revision` | 非临时远端动作必须提供且匹配；Host 把它作为发往 Edge 的 `base_revision`。缺失/过期 → 409 `车端方案版本已更新`；本机设备忽略。`scheme_*` 默认路由时仍需客户端传，不会自动补 |
| `base_groups_revision` | **`groups_apply`**：`device_schemes[device_id].groups_revision` | 本地设备与顶层 `groups_revision` 同源；**远端设备必须取设备视图（Edge 的计数）**，不能用 Host 顶层值（F3）。省略则不校验、后写覆盖前写，**永远显式带**。不匹配 → 409 `订阅组版本已更新` |
| `scheme` / `scheme_id` | 组/方案动作 | `scheme_id` 优先，也可用 `scheme`（名字）；都缺省用 `active_scheme`；无活动方案 → 422 `请先选择方案` |
| `build_id` | 可选（`groups_apply`） | 省略取设备当前 build；组的非空 `build_id` 必须与之一致，否则 422 |

**远端命令的转发映射（Host→Edge）**：

| 客户端字段 | Host 发给 Edge 的值 |
| --- | --- |
| `base_revision` | 只在 Host 校验 Host revision；**不会**作为 Edge 的 `base_revision` |
| `edge_revision` | 变成 Edge 命令的 `base_revision`（所以两个版本号不能互换） |
| `device_id` | 换成 Edge 侧 `remote.device_id`；返回时回填 Host key |
| `session_id` | Edge 当前会话；须与 Host 缓存一致 |
| `base_groups_revision` | 原样转发，由 Edge 与 Edge 的 `groups_revision` 比较 |
| `request_id` / `client_id` | 原样转发；Edge 进程也会做自己的成功幂等缓存 |

最短 JS 模板（Host；直连 Edge 时把 `API` 换成 `https://<EDGE_IP>:8765/api/v1` 并在 fetch 加 Bearer；`snap` 是**可重新赋值**的状态）：

```js
const API = 'http://127.0.0.1:8765/api/v1';
const CLIENT_ID = 'codex-vscode-1';
const getJSON = (r) => r.json();
let snap = await fetch(`${API}/workspace`).then(getJSON);

function body(action, extra = {}) {
  const dev = snap.devices.find((d) => d.device_id === snap.selected);
  const remote = dev.source === 'remote';
  return { workspace_id: 'default', client_id: CLIENT_ID, request_id: crypto.randomUUID(),
    base_revision: snap.revision, device_id: dev.device_id, session_id: dev.session_id,
    ...(remote ? { edge_revision: dev.edge_revision } : {}), action, ...extra };
}
// groups_apply 额外加：{ base_groups_revision: snap.device_schemes[dev.device_id].groups_revision, groups: [...] }
```

> 409/刷新后必须重新 `GET /workspace` 再构造 body（`body()` 闭包读的是最新 `snap`）；`device_schemes[dev].groups_revision` 也要每次重取。

## 3. 核心流程

### 3.1 建方案 → 加载 → `groups_apply` → 需求/最新值

以下 body 都要与 §2 公共字段合并；**远端设备再加 `device_id/session_id/edge_revision`**。

```jsonc
// 1) 建方案（不激活；重名 409 方案已存在；需随后 load）
{"action":"scheme_create","name":"Codex调试"}
// 2) 加载（active_scheme=name；把 watch/plots/favorites 复制到顶层；在线本地设备按新方案重配，失败回滚并 422）
{"action":"scheme_load","scheme_id":"sch_..."}
// 3) 整组替换（base_groups_revision 取 device_schemes[dev].groups_revision；见 §2）
{"action":"groups_apply","scheme":"Codex调试","base_groups_revision":4,
 "groups":[{"id":"g-fast","name":"速度环","enabled":true,"variables":{"<32位稳定key>":2},"log_sites":[]}]}
// 4) 生效视图（只读）
GET /api/v1/demand?device_id=<dev>        // variables[key].effective_period_ms + consumers[] + log_sites
GET /api/v1/latest                        // {deviceKey:{session_id, values}}，仅 online 设备
```

- `scheme_create` 只建定义、**不激活**；对非活动方案 `groups_apply` 只改方案数据、不重配设备。要影响 live，先 `scheme_load`。远端 `scheme_*`/`groups_apply` 走 Edge，Host 本地 `schemes` 不变。
- `groups_apply` **整组替换** `(scheme, device, 当前 build)` 的组：列表顺序即 `order`；删除组=提交不含它的新列表；清空=提交 `[]`；同设备其他固件的组保留。**≤32 组是每设备跨所有 build 合计（keep+new；第三轮已修，超限 422 原子回滚，不再只数当前 build）**；`variables` 的 key 是稳定 32 位 hex（不是变量名），周期必须是 int 且 ≥ `devices[dev].min_period`；`enabled:false` 不参与需求和 `watch` 镜像。未知 key 不会被索引拦截，但需求里忽略，检查 `device_schemes[dev].unmatched`。
- 任一校验/容量失败 → **422，原子回滚**（不落库、不改 revision/groups_revision/设备采样）。`base_groups_revision` 冲突 → 409+snapshot。成功后返回完整 snapshot；也可重新 `GET /workspace`。
- 生效周期/消费者：`GET /demand`（`kind` ∈ `group`/`watch`/`plot`/`temporary`/`recording`/`vofa_wave`/`mcp`）。`watch` 只是旧镜像（见 §5）；`/latest` 无变量级时间戳，`last_sample_age_ms` 是设备级。
- 409 重试流程见 §4.4；不要只靠 409 响应里的 snapshot 直接重发远端命令。

### 3.2 录制 → 历史查询

**录制只在 Edge 实例上执行**：`Workbench.record()` 要求 `settings.mode=="edge"`。✅ 当前实测：Host 本机设备（含 `demo-a`）`record_start`/`record_stop` → **422 `录制只能在数据源所属的 Edge 操作`**；Host 选中 `source=="remote"` 的设备时命令代理到 Edge，可用。直连 Edge 的 Codex 可直接录。**Host 本机录制（A 路径）当前没有入口；PC 实时镜像录制已取消 / 不实施（2026-12-16），不作为当前路线**（PC 端改为日志会话管理/归档/Excel 导出，见 PC日志会话管理、[变量标注Excel导入导出](变量标注Excel导入导出.md)，新需求待落盘/待集成；§6）。

```jsonc
{"action":"record_start", /* 公共信封 + device_id/session_id；远端再加 edge_revision */ }
{"action":"record_stop",  /* 同上；停止原因 "用户停止" */ }
```

- 前提：设备 `online`、已绑定索引、有非空需求（组/watch/波形等）；否则 422（如 `录制前需确认固件与索引`、`先选择需要记录的 Watch 或波形`）。Host 上靠 `source=="remote"` 选择录制目标。
- 返回 **`recorder.state()` 不是 snapshot**（不递增 revision）：`active, device_id, session_id, segments, samples, dropped, remaining_bytes, reason, gaps, events, origin, indexed, history_error, quota, quota_mode, quota_structure_reserve_bytes, quota_dropped`。远端返回的 `device_id` 回填 Host key。录制状态也在 `snapshot.recording`（选中设备为远端时取 Edge 的 `recording`，否则取 Host 本机 recorder）。
- `origin` 当前**恒为 `"manual"`**；`settings.record_auto` 只在 Edge 生效且也没有传 `origin="auto"`（F14）；`recording.capabilities` 字段不存在。不要用 `origin=="auto"` 或 `recording.capabilities`。

停后查询（`session_id` 从 `sessions` 列表取；查询按需扫描 MCAP）：

| 路由（均 `GET /api/v1`，均 `require_edit`） | 关键参数 | 响应要点 |
| --- | --- | --- |
| `/history/sessions` | `device_id,build_id,session_id,status,incomplete,origin,from_ms,to_ms,page=1,page_size=20,order=desc` | `sessions,total,page,page_size,has_more`；`sessions[*]` 含 `session_id,status,reason,started_at,stopped_at,samples,dropped,gaps,events,segment_count,variables,duration_ms,updated_at` |
| `/history/sessions/{session_id}` | **只认 `device_id`**（`include_segments`/`recordings_dir` 不是 HTTP 参数，传了被忽略） | 单会话 + `segments` |
| `/history/segments` | `session_id,build_id,include_incomplete,include_corrupt,verify,page,page_size` | `segments,total,page,page_size,has_more`；`status` ∈ `complete/incomplete/corrupt/missing` |
| `/history/samples` | `session_id,var_key,var_keys,call_site,source,line,from_ms/to_ms,from_us/to_us,max_points,include_incomplete,include_corrupt,page,page_size,order=asc` | `samples,series,gaps,gaps_truncated,gap_count,missing_samples,raw_total,time_estimated,segments,...` |
| `/history/events` | `session_id,kind,kinds,var_key,actor,request_id,level,text,text_contains,from_ms/to_ms,page,page_size,order=desc,…` | `events,total,page,page_size,has_more` |
| `/history/params` | `session_id,var_key,result,actor,request_id,from_ms/to_ms,page,page_size,order=desc` | `changes,total,page,page_size,has_more` |
| `/history/stats` | 同 samples（`max_points/page/page_size/order` 除外） | `sessions,segments,samples,gaps,events,params,variables,range,time_estimated,incomplete,corrupt` |
| `/recordings`、`/recordings/{filename}` | — | 既有接口：只读 **Host 本机**录制目录；不代理远端。文件名正则 `[0-9a-f]{32}-[0-9]+\.mcap(?:\.incomplete)?` |

- 多值参数是**逗号字符串**：`var_keys=a,b`、`kinds=log,gap`（不是重复 query key）。`max_points` 是**每个变量序列**的上限（不是整响应），返回点带 `downsampled/role`；`page/page_size` 上限：sessions 200、segments 500、samples 10000、events/params 1000。大范围查询务必带 `session_id`/`var_key`/时间范围/`max_points`。
- 时间：`source_us` 是 MCU 单调时间；`time_ms` 是估算墙钟。`time_estimated:true` 时勿拿 `time_ms` 做跨查询精确对比；严格时间用 `source_us`。缺口 `gaps` 已按 `(session_id,var_key)` 合并去重（`gap_count/missing_samples` 是全量；`gaps` 最多 2000 条，截断看 `gaps_truncated`）。
- **历史状态码（✅ 当前实现；第三轮已统一时间区间校验）**：未知 session → **404**（7 条路由）；参数非法（`page=0`、`order=sideways`、`max_points=0`、有会话时 `verify=bogus`、**反转时间区间** `from_ms>to_ms`/`from_us>to_us` 等）→ **422**；内部异常 → **500**（不伪装 422，不暴露内部信息）；空库/无匹配 → 200 空结果。远端经 Host 代理时 **保留 Edge 的 404/422/5xx**；网络/超时 → 409；Edge 200 非 JSON → 502。已知残余边界：**空库** `GET /history/segments?verify=bogus` → 200（无数据可校验）。
- **时间区间参数（第三轮审计修订，勿按旧口径）**：修复前只有 `samples`/`stats` 校验，`sessions`/`events`/`params` 的 `from_ms=20&to_ms=10` 返回 **200 空**；`history-validation` 落地后，`_time_range` 已接入 `list_sessions`/`list_segments`/`query_events`/`query_params`/`query_samples`/`stats`，以上 6 类入口反转区间统一 422（`detail` 字符串如 `from_ms 不能大于 to_ms`；负值 422；非整数 FastAPI 422 数组）。**`sessions`/`params` 只声明 `from_ms/to_ms`**，对它们传 `from_us/to_us` 会被忽略并 200，**不是 422**；`from_us/to_us` 仅 `events/samples/stats` 支持。**`/history/segments` 路由的 from/to 4 参数尚未接线（待 lead 收尾）**：HTTP 传反转区间当前仍可能 200（标待验证）；History 层 `list_segments` 已校验两对区间（`from_us/to_us` 只校验、不裁剪分段）。远端的反转区间独立代理用例待验证。回归：`tests/test_history_round3.py` 11 项。
- **大查询会阻塞网关（⚠️ 第三轮审计高项，当前未修/修复中）**：`history_local()` 在 async 路由里同步解析 MCAP，大范围/无过滤查询或大 `max_points` 会占用事件循环并占内存，期间其它请求（`/latest`、控制、录制等）可能变慢。客户端必须限定 `session_id`/`var_key`/时间范围、用 `max_points`、避免并发大查询；不要据此声称“历史查询不影响实时性”。
- 远端历史：Host 把 `device_id` 换成 Edge id 并回填响应**顶层** `device_id` 为 Host key；`sessions[*].device_id` 等嵌套字段仍是 Edge id（用 `session_id` 关联）。Edge 的录制/历史在 Edge；**Host 的 `/recordings*` 不代理远端**，下载远端录制请走 `/history/*` 或直连 Edge。
- 旧部署探测：未接线/旧路径 404/405，旧版本还可能对历史错误返回 500；先探测再显示历史页。

### 3.3 重连

`POST /api/v1/devices/{device_id}/reconnect`，`require_edit`，body 可空或 `{"session_id":"<devices[dev].session_id>"}`。`device_id` 是 Host key / 稳定设备标识（不是 COM 号）。

| 设备类型 | 行为 / 结果 |
| --- | --- |
| Host 本地串口 | 按已知 `serial_paths[key]` 重枚举并校验 `stable_id`；成功 200（`state` 通常 `online`）；无已知路径/端口消失/不唯一/变成另一台 → 422。Host 忽略 body `session_id` |
| Edge（直连） | body `session_id` 非空且不匹配 → 409 `设备会话已切换`；否则 `recover_managed()`；demo 或未配置 `serial_port` → 422 `当前网关没有由配置管理的 Edge 串口` |
| 远端车辆（Host 代理） | Host 用当前会话调 Edge `managed/recover` 再 `refresh()`；成功 200；远端标识未建立、Edge 错误/不可达/超时、recover 后 refresh 失败 → 409（`detail` 给出原因）；未知设备 → 404；非法 JSON → 422 |

- 成功响应：`{device_id, state, paused, retry_at, last_error, managed, handshake, snapshot}`；`handshake` = `{protocol, build_id, slots, min_period, param_flash, image, transport}`。`snapshot` 是重连后 Host 快照；直接用来刷新版本。
- 重连只重建会话/订阅，**不回放未确认写**；旧会话的临时 watch 不参与新会话；失败不要循环暴力调用；409 后 `GET /workspace` 刷新；`state/paused/retry_at/last_error` 如实展示（`retry_at` 为 epoch ms 或 null）。✅ 自动化；真机重连/掉线时序 🧪。

### 3.4 Flash 只读

`GET /api/v1/flash?device_id=<dev>` 或 `GET /api/v1/flash/records?device_id=<dev>`（两者完全相同；`device_id` 省略取 `selected`）。`require_edit`（Edge 未配对 → 403）；未知设备 → 404；远端走 Host 代理，不可达/Edge 错误 → 409，响应附 `source:"edge"`，`device_id` 回填 Host key。

```json
{
  "device_id": "demo-a", "build_id": "…", "boot_id": "…", "supported": true,
  "records": [{
    "device_id": "demo-a", "build_id": "…", "var_key": "…", "name": "a",
    "value": 42, "current_value": 42, "result": "saved",
    "state": "verified_this_boot", "confirmed_at": 1797348647758, "boot_id": "…",
    "writer": "local", "request_id": "req-7"
  }]
}
```

- `supported` = 设备 `FEATURE_PARAM_FLASH` 能力位；`records` 是**网关账本**（每 `(device,build,var_key)` 仅最近一次已确认保存），不是 MCU Flash 内容清单。
- `state` 只有两态：`verified_this_boot`（记录 `boot_id` == 当前 `boot_id`，均非空）/ `last_confirmed`（其他情况，含重启后）；**两者都不是“车端本次读回核验”**，别把 `last_confirmed` 标成“本次上电已验证”。
- `value` 是保存时确认值；`current_value` 取当前 RAM 最新采样（无样本/非有限为 `null`）；两者不要互相推导。
- 只有 `write` 且 `persist:true`、`state=="verified"`、`flash=="saved"` 才落账；失败/`unknown` 不覆盖旧记录。
- **不要用/没有**：Flash 枚举、删除、恢复、擦除、批量恢复、切方案自动擦写；`/flash` 只读，不要 PUT/POST。`supported=false` 时不显示“已保存”列表，但账本仍可能有历史记录。

### 3.5 VOFA+：本机限制

- `GET /vofa` 与 `POST /vofa` 都是 `require_local`；`POST /vofa` 还要求 `mode=="host"`。**Edge 上 `POST /vofa` → 403 `在运行 VOFA+ 的电脑上使用本机 Host`**；Host 选中远端设备时 `POST /vofa start` → **422 `在车辆所属 Edge 上修改订阅`**，且 `GET /vofa` 返回的 `selection` 仍是 Host 本地方案，不代表远端。
- **只有 `mode=="host"` 且选中 `source=="local"`、设备 `online` 且索引/会话匹配时**才应使用 `start`/`select`。注意：选中的是远端设备时 `POST /vofa select` 在源码里仍可能 200，但它只改 Host 本地 `vofa`、不影响 Edge——不要把远端界面接到 `POST /vofa`；远端只读展示 `device_schemes[dev].vofa`（不提供 start/stop）。`stop` 只在本机 Host 有效，可随时调用，不需要 device/session/index。
- `GET /vofa` 返回 `active, selection, log_forwarding:"plugin", capabilities:{gateway_wave:true, gateway_log:false, firewater:false}`；活动时另有 `device_id, port, sent, dropped, channels, keys, period_ms`。`gateway_wave:true` 不是启动开关；**`gateway_log`/`firewater` 为 false**：LOG 仍由插件 RawData UDP 9872 发送，网关只发 JustFloat 波形到 `127.0.0.1:<port>`（默认 9871）。
- `POST /api/v1/vofa`：`start` = `{action:"start", device_id, session_id, index:<当前 active_index.digest>, keys:[…], port:9871, period_ms:20}`；`select` 同 body 只保存选择；`stop` = `{action:"stop"}`。`keys` 必须 1–32 个、无重复、都在当前索引；`port` 1024–65535；`period_ms` 1–65535 整数。设备/会话/索引不匹配 → 409；其它校验 → 422。`start` 成功后 `vofa_wave` 进入 `/demand`。
- 保存/清空：`POST /workspace {"action":"vofa_save","scheme_id":"<活动方案>","wave":{"keys":[…],"port":9871,"period_ms":20},"log":{…}}`。**`POST /vofa select` 不允许空 keys（1–32），不能用来清空**；清空用 `vofa_save` 的 `wave.keys:[]`。`vofa_save` 的未知 `scheme` 会静默写顶层、被活动方案遮蔽（200 但 `GET /vofa.selection` 不变）——总是传存在的活动方案 `scheme_id`，保存后回读 `GET /vofa` 的 `selection`（本机）校验；远端只读 `device_schemes[dev].vofa`。
- 状态：Host 本机 VOFA 选择/启停自动化 ✅；VOFA+ GUI 实际通道顺序、远端/真实 Edge VOFA 🧪（远端本就不支持启动）。

### 3.6 变量标注（annotations）最短用法（v1.0 人工标注）

**定位**：变量标注是上位机侧元数据（显示名、含义、单位、显示/期望范围、枚举标签、人工 tags、来源/置信度/作者），按 `(build_id, var_key)` 存于**当前网关自己的** `Store` 数据库（`gateway.sqlite3`，与 `idx`/`state` 同库、独立 4 张表；单一权威数据源）。
它**不是**录制快照、**不是** MCU LOG：不下发设备、不改变采样/订阅/录制/参数写入；当前历史/LOG 查询也不会自动附加标注。
**v1.0 以人工标注为主**：普通用户直接在工作台前端（变量列表行内「标注」→ 面板编辑/保存/删除/修订恢复）或经 HTTP 使用，**不依赖 Codex、MCP、suggest 或任何模型**；AI 候选与模型 API 归入 v1.1（`/suggestions` 仅作为可选纯函数保留）。

**探测**（只读）：

```text
GET /api/v1/health                          → capabilities 含 "annotations"（共 15 项）
GET /api/v1/annotations?limit=1             → 200 {"items":[],"total":0,"limit":1,"offset":0,"has_more":false}（空库）
GET /api/v1/indexes → GET /api/v1/indexes/{digest}  → 选真实 (build_id, var_key) 与 variable 元数据
```

- 404/405 → 旧部署/未接线；403 → 未配对/跨源；`GET /annotations/{build_id}/{var_key}` 的 404 `{"detail":"标注不存在"}` 只表示当前无标注。
- 标注可写入任意满足规则的 `(build_id, var_key)`（即使不在 `idx`；列表里 `variable: null`）。`build_id ≤128`、`var_key ≤256`，去首尾空白后非空、无内部空白/控制字符；建议用索引的 32-hex `var_key`（含 `/` 的 key 无法经两段路径寻址）。

**权限与身份**：全部 9 条路由（读列表/读单条/revisions/PUT/POST upsert/DELETE/restore/suggestions/suggest）在 handler 开头统一调用注入的现有 `require_edit`；**读与写同一权限**。本机回环 → actor `"local"`；已配对 Edge（HTTPS + Bearer）→ actor 为配对名；未配对/跨源/错误 Origin → 403（`require_edit` 原样透传）。`author` 一律取 actor，**body 里的 `author` 被忽略**；读端点忽略 actor。没有独立只读 token/角色/scopes、没有独立写入开关、没有 force 二次确认令牌、没有额外 Origin/CSRF、没有限流配额/独立审计。

**写入（PUT 或 POST `/api/v1/annotations/{build_id}/{var_key}`，两者都是 upsert，成功固定 200）**：

- body 是 JSON 对象，**至少含一个可编辑业务字段**：`display_name` / `description` / `unit` / `range` / `enum_labels` / `tags` / `provenance` / `confidence`；空对象或只带 `author`/只读字段/`expected_revision`/`force` → 422 `至少提供一个可编辑字段：…`（不产生空修订、不改 author）。
- 局部合并：只改出现的字段；`null`/`[]`/`{}` 清空（清到所有内容字段都为空 → 422 `标注内容不能全为空；如需移除标注请调用 delete()`，要删除请用 DELETE）。
- 未知字段 → 422 `未知字段：...`；`build_id`/`var_key` 可省略（路径注入），若在 body 出现必须与路径一致；`created_at`/`updated_at`/`revision` 可回传但被忽略；`author` 被忽略。
- `expected_revision`：非负整数或省略/`null`（不校验，**不推荐**）。`0` = 必须尚不存在（新建）；`n>0` = 当前 `revision` 必须为 `n`（编辑带加载/上次保存后的 revision）。**客户端应始终显式带**。
- `force`：仅 JSON body 的布尔值，默认 `false`；查询串里的 `force` 被忽略；`"true"`/`1` → 422。
- 字段：`display_name ≤256`、`description ≤4000`（可多行）、`unit ≤64`；`range = {"min"?: number, "max"?: number}`（有限数字，`min ≤ max`，**仅显示/期望范围，与写参数安全/审批无关**）；`enum_labels = {原始值: 标签}` ≤256 项（键 ≤64 无空白，标签非空 ≤128）；`tags` string[] ≤32、每个 ≤64（casefold 去重、空白归一）；`provenance ∈ manual|code-ai|imported`，新建默认 `manual`、更新时不传沿用旧值；`confidence` 0–1 有限数字，`code-ai` 必填（否则 422；切换 provenance 未显式给 `confidence`/`author` 会清旧值）。

**读取/搜索（`GET /api/v1/annotations`，只读）**：查询参数 `query`（别名 `q`，≤1000 字符；空白分词 AND；大小写不敏感；匹配 `display_name/description/unit/tags/enum_labels/var_key` 及索引 `name/file/type_name/scope`；中文词支持有序子序列，如“左轮速度”命中“左轮实际速度”）、`build_id`（精确）、`var_key`（**精确**，数据层参数化 SQL 原生下推，`total/has_more`/分页精确）、`tag`（精确标签，大小写不敏感、空白归一）、`file`（索引项目相对路径子串，`/`=`\`、忽略前导 `./`，只对 `idx` 命中的变量生效；孤儿标注带 `file` 时被排除）、`provenance`、`limit` 1–500（默认 50）、`offset ≥0`。
响应 `{"items":[{"annotation": record, "variable": {...}|null}], "total", "limit", "offset", "has_more"}`，按 `updated_at DESC, build_id ASC, var_key ASC`；`variable` 只读自 `idx`（`key/name/file/type_name/scope/line`）。
`GET /annotations/{build_id}/{var_key}` → 200 完整 record（14 字段：`build_id, var_key, display_name, description, unit, range, enum_labels, tags, provenance, confidence, author, created_at, updated_at, revision`）或 404 `标注不存在`。
`GET /annotations/{build_id}/{var_key}/revisions` → 200 `{"items":[{revision, action, snapshot, actor, recorded_at}, ...]}`，最新在前；`action ∈ create/update/delete/restore`；从未标注 → 200 `{"items":[]}`；删除后仍可读。

**409 冲突（顶层 `detail` + `code` + `existing`，不是 workspace 的 409；不要刷新 `/workspace`）**：

| `code` | 触发 | 客户端动作 |
| --- | --- | --- |
| `revision_mismatch` | `expected_revision` 不等于当前版本（含 `0` 但已存在）；`existing` 为当前 record（删除不存在且带正数锁时 `null`） | 用 `existing` 或重新 `GET` 单条 + `revisions` 刷新，让用户确认后再以新 `expected_revision` 保存；**不自动用旧 revision 重试** |
| `provenance_protected` | 受保护来源覆盖：`code-ai`/`imported` 覆盖 `manual`，或 `code-ai` 覆盖 `imported`（`existing` 为当前 record） | 展示 `existing` 与覆盖后果；**用户在前端弹窗明确确认后**，同一请求 body 加 `"force": true` 重发；不自动 force、不自动重试；无确认令牌。人工（`manual`）覆盖任何来源不需要 `force` |

`force:true` 只绕过来源覆盖保护，**不绕过**乐观锁/字段校验/空更新。v1.0 人工标注默认 `manual`，正常人工流程不会触发 `provenance_protected`；该契约留给可选 suggest 候选/未来 AI 与导入（v1.1）。

**删除**：`DELETE /api/v1/annotations/{build_id}/{var_key}`，`expected_revision` 放 query（`?expected_revision=n`）或 body `{"expected_revision": n}`（两处都非空且不同 → 422；`author` 被忽略）。成功 200 `{"deleted":true,"build_id":...,"var_key":...}`；本来不存在（无锁或 `0`）→ 200 `{"deleted":false,...}` 幂等，不写修订；过期锁 → 409 `revision_mismatch`。只删当前标注 + 标签索引 + 追加一条 `delete` 修订（快照为被删前内容）；**不动 `idx`/变量/采样/其它数据**。删除后 `GET` → 404、`revisions` 仍含 `delete` 条目。

**恢复**：`POST /api/v1/annotations/{build_id}/{var_key}/restore`，body `{"revision": <目标正向历史 revision>, "expected_revision": <对当前行的锁>, "force"?: bool}`（`author` 可回传但忽略）。删除/不存在后恢复用 `expected_revision: 0`；成功 200 新 record（**新 revision 延续单调，如 r1→…→delete r4→restore r1 = r5**；`updated_at` 新；内容来自目标 snapshot，含 `provenance`/`confidence`；`actor` 取当前 actor；当前行存在则保留原 `created_at`，不存在则取当前时间），并追加 `restore` 条目；历史不删。目标不存在 → 404 `找不到修订版本：N`（先查目标，后校验锁）；目标是 `delete` 条目 → 422 `不能恢复到删除版本；如需删除标注请调用 delete()`；过期锁 → 409 `revision_mismatch`；把当前 `manual` 恢复成 `code-ai`/`imported`（或 `imported`→`code-ai`）→ 409 `provenance_protected`，用户确认后带 `force:true` 重发。`delete` 记录本身不能恢复成内容。

**错误与上限**：401/403（`require_edit`）；404（`标注不存在`、`找不到修订版本：N`）；409（上表）；413（upsert/DELETE/restore 请求体 > **1 MiB**；suggest > **8 MiB**，`{"detail":"上传超出限制"}`）；422（业务 `AnnotationValidationError` → `{"detail":"中文"}`；FastAPI 查询/路径类型错误 → `{"detail":[...]}` 数组；未知字段、空 patch、内容全空、非法 key/`limit`/`offset`/`force`/`expected_revision`、`source_text` >500,000 字符等）；500（`标注服务未初始化`、`授权依赖未返回有效主体`、普通 `ValueError`/`RuntimeError`/非 busy SQLite 错误；不回显内部异常文本）；503（SQLite busy/locked → `{"detail":"标注库繁忙，请稍后重试","code":"busy"}`）。不新增限流/配额。

**可选 AI 候选（不属 v1.0 主流程）**：`POST /api/v1/annotations/suggestions`（别名 `/suggest`），body 仅 `{"var": {...}, "source_text": "..."}`；纯函数内置 `heuristic-v1`（**不读写 DB、不读本地文件、不联网、不调用模型**），返回 `persisted:false`、`requires_confirmation:true`、`candidates[{fields, confidence, field_confidence, evidence, notes}]`、`warnings`；`source_text ≤500,000` 字符。**永不自动保存**；如人工决定采纳，由客户端显式 `PUT` 候选 `fields` + `provenance:"code-ai"` + `confidence` + `expected_revision`（覆盖 `manual` 时先 409 `provenance_protected`，用户确认后带 `force:true`）。AI 模型 API 配置、Codex 集成、自动采纳归入 v1.1。

**前端**：`gateway/smartcar_debug/web/` 已含变量标注面板（`index.html`/`workbench.js` 的「标注」入口 + `annotations.js`/`annotations.css`）：单变量人工编辑（显示名/说明/单位/范围/标签/枚举标签）、保存、409 冲突（保留本地输入 + 冲突条，可载入最新/继续编辑/复制本地内容）、`force` 仅 `window.confirm` 确认后发送、删除、修订历史与恢复到指定版本、未保存修改切换确认；变量列表/Watch 列表展示标注中文名/单位/标签（单位只取标注 `unit`，不混用索引单位）。AI 候选为默认折叠的次要可选区（内置启发式，不调用外部模型、不自动保存、不自动 force）。真实浏览器 E2E（临时 demo 网关 + headless Edge CDP，155 项断言）由 `web-ui` 完成，细节与验证以 [变量标注前端接入.md](变量标注前端接入.md) 为准。

**MCP（可选只读开发者通道，普通用户不需要）**：实际 stdio MCP Server 在旧 16 个工具后追加 3 个只读/不落库工具（共 **19 个**）：`smartcar_search_annotations`（`query/build_id/var_key/tag/file/provenance/limit/offset`）、`smartcar_get_annotation`（`build_id, var_key`）、`smartcar_suggest_annotation`（`build_id, var_key, source_text`，不落库）。它们经 `--data-dir` / `SMARTCAR_MCP_DATA_DIR`（默认 `~/.smartcar-debug/host`，**必须与网关 data_dir 一致**）直接读同一 SQLite；**写工具 `smartcar_annotate_variable` 不注册**、不自动 upsert/force、不调用网关 HTTP 标注路由；`--check` 仍只做 `smartcar_status`（不打开标注库）。细节见 [变量标注MCP接入.md](变量标注MCP接入.md)。

**v1.0 边界（不要按已上线调用）**：无 Host↔Edge 标注同步/远端代理（Host、Edge 各写各自 DB）；无独立只读 token/角色/scopes、无 force 令牌、无独立写入开关、无限流/配额/独立审计、无离线冲突/多版本矩阵；无录制快照/定义版本冻结（改标注后旧录制若将来附加标注只会看到当前态）；无数组/结构体批量、跨固件继承、标签管理增强、导入导出/团队共享/Excel、波形图例、AI 模型 API 配置（均 v1.1 延后）；`annotation_source.py` 本地源码窗口仍是未接入的可选原型。可复制示例与验证记录见 [examples/annotations/http_quickstart.md](../examples/annotations/http_quickstart.md)。

## 4. 错误码、冲突与幂等

### 4.1 HTTP 状态速查

| 状态 | 典型来源（当前源码） | 客户端动作 |
| --- | --- | --- |
| **409 + `snapshot`** | workspace 冲突：`base_revision`/`edge_revision`/`base_groups_revision` 过期、`request_id` 复用、方案重名、会话切换、控制权、`已有自定义订阅组…`；以及**远端 workspace 的 Edge 409**（F1 已修：Host 返回 409 + Edge `detail` + Host snapshot） | 按冲突处理；**重新 `GET /workspace`** 后重算令牌；不显示成“参数错误”；见 §4.4 |
| **409 无 snapshot** | 其它远端代理端点（`/demand`、`/flash`、`/schemes/import`、`/schemes/export`、`/reconnect`、`/managed/recover`、远端 `/logs`）的任意 Edge 非 2xx；`/schemes/import` 重名；`/logs` POST 校验（含设备不存在）；`/vofa` 设备/会话/索引不匹配 | `detail` + 重新 `GET /workspace`；不要假设有 snapshot；`/logs` 409 不一定是版本冲突 |
| **422** | workspace 参数/组校验、槽位/周期容量、`找不到方案`、`请先选择方案`、在线设备重配失败；远端 workspace 的 Edge **非 409** 全部（404/422/500/502/503 都变成 422，`detail` 为 Edge detail 或 `Edge HTTP <code>`）；Host 本机 `record_start/stop`；`/vofa` 参数校验 | 展示 `detail`；**不自动重试**；`groups_apply`/`import` 的 422 保证未提交；远端 workspace 的 422 可能是 Edge 内部错误 |
| **404** | 未知设备（`/demand`、`/flash`、`/reconnect`）；本地 `/schemes/export` 找不到方案；history 未知 session；`/recordings/{filename}` 不存在/非法名 | 清理选择/刷新；history 显示“会话不存在” |
| **403** | Edge 未配对或跨源；`/vofa` 非本机/Edge；`POST /logs` 未配对等 | 检查 HTTPS + Bearer + Origin + 角色；Edge 直连读 `/history*` 也要 Bearer |
| **413** | workspace body >32 KiB；`/schemes/import` >1 MiB；`/logs` >1 MiB | 拆小/提示超限 |
| **405** | `SMARTCAR_LOGS=0` 时 `POST /logs`（路由未装载） | 提示网关未启用日志服务 |
| **500** | history 内部异常；`scheme_import` 的 `vofa.wave:null` 等畸形输入（F9） | 通用错误；history 的 500 不要伪装成 422 |
| **502** | 远端 history 返回非 JSON；Host `POST /edges` 的非预期异常（一般连接失败是 422） | 通用网络/代理错误 |

- workspace 409 的 `snapshot`：本地冲突是冲突时的最新快照；**远端 Edge 409 的 snapshot 是 Host 当前完整快照，失败请求不会额外 refresh**，缓存的 `edge_revision`/`groups_revision` 可能仍是旧值。所以**远端 409 后必须重新 `GET /workspace`**；若刚取到的 `edge_revision` 还没变，等 Host 后台轮询（约 0.35 s 周期）后重取，再重试。不要用旧 `edge_revision` 连打。
- 旧部署（未含本轮 F1 修复）会把远端 workspace 的 Edge 409 变成 422+仅 detail。判断：422 且 `detail` 含 `版本已更新`/`请求 ID`/`控制权`/`已存在`/`会话` 等冲突语义时，按冲突流程 `GET /workspace` 重试；不要当参数错误。
- 常见 `detail`：**422** 如 `请求格式无效`、`缺少请求或客户端身份`、`找不到工作区`、`找不到方案`、`请先选择方案`、容量/周期校验；**409** 如 `工作区版本已更新`、`车端方案版本已更新`、`订阅组版本已更新`、`请求 ID 已被另一个操作使用`、`设备连接已切换`/`车辆会话或目标已切换`、`方案已存在`/`方案名已存在`。`detail` 可能是中文文案，FastAPI 查询参数类型错误时也可能是数组；按类型分支。
- **变量标注（`/api/v1/annotations*`，§3.6）是独立错误域，不套用 workspace 的 409 重试骨架**：`409 {"detail":..., "code":"revision_mismatch"|"provenance_protected", "existing": record|null}` 无 `snapshot`，不要 `GET /workspace`；`404` 为 `标注不存在` / `找不到修订版本：N`；`422` 为字段/参数/空 patch/内容全空/`source_text` 超限等；`413` 为 1 MiB（写）/8 MiB（suggest）上限；`503 {"detail":"标注库繁忙，请稍后重试","code":"busy"}`；`500 {"detail":"标注服务未初始化"}` / `{"detail":"授权依赖未返回有效主体"}`。`force` 只在 body 生效（query 忽略），`author` 取认证主体。

### 4.2 History 状态码（单独记住）

| 情况 | HTTP | 说明 |
| --- | --- | --- |
| 未知 session（7 条 history 路由均适用） | **404** | `detail` 如 `找不到录制会话：…` |
| 参数范围/枚举错误（`page=0`、`max_points=0`、`from_ms>to_ms`、`from_us>to_us`、负时间、`order/verify` 非法、`page_size=0` 等） | **422** | `HistoryValidationError`；第三轮后 `sessions/events/params/samples/stats` 反转区间统一 422（`sessions`/`params` 只支持 `from_ms/to_ms`；传 `from_us/to_us` 被忽略→200）；`segments` 的 history 层已校验但 HTTP 路由 from/to 参数**待接线**（当前可能 200）。查询参数类型错误由 FastAPI 直接 422（`detail` 数组） |
| 内部错误（SQLite/IO/普通 `RuntimeError`/非校验 `ValueError`） | **500** | 不捕获、不暴露内部细节、不伪装 422 |
| 远端 Edge 返回 404/422/500（经 Host 代理） | 原样 404/422/500 | 保留 Edge `detail`；仅网络/超时 → 409；200 非 JSON → 502 |
| 空库/未知设备/无匹配 | 200 空结果 | 不报错；`segments?verify=bogus` 空库例外地返回 200（有会话时 422） |

### 4.3 `request_id` 幂等：只保“同进程、已成功、原样重发”

- 缓存键 `(principal, client_id, request_id)`，值是**整个命令摘要（digest，含 `base_revision`、`device_id` 等所有字段）+ 响应**；FIFO 256 条；**只在进程内，不持久化**。
- **只有成功响应进入缓存**。失败（409/422/网络错误）不占缓存：修正 `base_revision`/`edge_revision` 后，理论上可复用同一 `request_id`；但推荐**每次重试换新 `request_id`**，语义更简单。
- 同一 `request_id` + **完全相同 body** 重发 → 直接返回缓存响应（不重复执行、不改 revision；响应里的 snapshot 是成功当时的，可能已过时；需要最新状态再 `GET /workspace`）。用于“已成功但响应丢失”的同 body 重放。
- 同一 `request_id` + **任何字段变化**（含补 `workspace_id:"default"`、改 revision）→ 409 `请求 ID 已被另一个操作使用`（针对已成功的请求）。
- **重启/多进程后缓存丢失**：同 `request_id` 会重新执行，写入尤其不要跨重启自动重放；重试前先 `GET /workspace`/`GET /latest` 核对是否已生效。
- `write` 与不可逆/有副作用的动作不自动重试；`watch_temporary`/`watch_renew` 等临时动作也按相同规则但 `base_revision` 可旧。远端命令的 `request_id` 会原样转发给 Edge（Edge 也有自己的进程内成功缓存）。

### 4.4 409 重试骨架（仅用于可重放的方案/组操作；`write`/录制不要套用）

```js
async function sendReplayable(action, extra = {}) {
  for (let i = 0; i < 3; i++) {
    if (i) await new Promise((r) => setTimeout(r, 400));      // 让 Host 轮询刷新 Edge 快照
    snap = await fetch(`${API}/workspace`).then(getJSON);      // 永远不用旧令牌重试
    const res = await fetch(`${API}/workspace`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body(action, extra)),               // 每次新的 request_id
    });
    const data = await res.json();
    if (res.status !== 409) return { status: res.status, data };
    // 409: 丢弃旧令牌/旧 snapshot，回到循环顶部重新 GET；data.detail 可显示给用户
  }
  throw new Error('版本冲突，请稍后重试');
}
```

## 5. 旧客户端兼容、`scheme_save`、删除与 plots

| 主题 | 当前事实（源码为准） | Codex 做法 |
| --- | --- | --- |
| 平铺 `watch` 镜像 | `mirror_watch` 遍历该设备**所有 build** 的**启用组**，每个 key 取最短周期 → `scheme.watch[dev]`；`device_schemes[dev].watch` 是同一镜像；`snapshot.watch[dev]` 是顶层旧镜像（远端由 Edge 快照注入） | 只把它当**旧客户端视图**；**生效需求看 `/demand`**；组编辑读 `device_schemes[dev].groups`（已按当前 build 过滤）并整组 `groups_apply` |
| 顶层 `watch` 何时同步 | 活动方案且设备有组（哪怕全停用）时需求**只读组**，不读顶层 `watch`；顶层 `watch` 仅在 `scheme_load`、旧 `watch` 动作、活动方案 `groups_apply`（且设备在线有索引）时同步；**重启不会自动回灌** | 重启/离线重连后若顶层 `watch` 空，先 `scheme_load` 或直接读 `device_schemes[dev].watch`；不要用旧 `watch` 去覆盖服务端组 |
| 旧 `watch` 动作 | 活动方案已有组时只写“默认组”（没有则建），不改命名组；`period:null` 只从默认组移除该 key；无活动方案/方案无组时才写顶层 `watch` | 旧功能保留兼容，但新 UI 的组编辑不要走 `watch`；同一设备不要混用旧 `watch` 与命名组 |
| `scheme_save` ≠ 复制 | `scheme_save` 只按 `name` 寻址；把**顶层** `watch/plots/favorites` 深拷贝进方案，**保留方案已有 `groups/logs/vofa`**；新方案若顶层 watch 非空会被归一化成默认组；**不激活**、不改 `groups_revision`。`scheme_copy` 才完整深拷贝 `groups/logs/vofa/watch/plots/favorites`，新 scheme id、所有组 id 重建、`groups_revision+1`、不激活 | 另存/覆盖旧快照用 `scheme_save`；要完整复制用 `scheme_copy`（`name`+`source`） |
| 删除活动方案 | 当前源码：`active_scheme = null`（键恒在；F7 已修；旧部署可能缺键 → 用 `?? null`）。顶层 `watch/plots/favorites` **保留**；对在线本地设备按删除后的需求重配（保留顶层需求 + 临时 + 录制 + VOFA + external）；重配失败 → 回滚并 **422**、不提交删除、可重试；其他方案/Flash 不动。远端 `scheme_delete` 由 Edge 执行同样逻辑 | 删除活动方案**不等于释放保留的顶层 watch**：要释放需 `scheme_load` 其他方案，或旧 `watch` 逐 key `period:null`；409/422 按 §4 处理 |
| `plots` 与 `scheme_save` | `plot` 动作只写顶层 `plots`；但 `scheme_save` 会把顶层 `plots` 深拷贝进方案，`scheme_load` 再恢复到顶层并参与需求（`/demand` 出现 `kind:"plot"` 消费者）；`scheme_copy`/无 target 的 `scheme_import` 也复制方案内旧 `plots`。**P0 已改正（截至写作时的 02:51 版 §3）；若旧副本仍见“不保存进方案”旧句，以源码/§3 为准** | 不要把 `plots` 当“绝不进方案”的临时字段；希望临时就在 `scheme_save` 前或 `scheme_load` 后清掉（`plot` 对相应 key 传 `period:null`）。读取顶层 `plots` 时意识到它可能来自方案快照 |
| `device_schemes[dev].vofa` 回落 | 本地设备：仅活动方案的 vofa；**无活动方案时是 `empty_vofa()`，不回落顶层 `config.vofa`**（只有 `GET /vofa.selection` 回落）。旧 Edge 快照缺 `device_schemes` 时回退形状可能缺 `active_id/vofa/unmatched` | 本地无活动方案时用 `GET /vofa` 的 `selection`/`snapshot.vofa`；`device_schemes` 字段全部 `??` 默认值 |
| `scheme_rename` | 旧引用必须是 `scheme_id`（或 `source`/`copy_from`）；只传 `name` 会被当新名查旧方案 → 通常 422 `找不到方案` | 重命名传 `scheme_id`+新 `name` |
| 旧 `active_scheme` 缺键 | 仅旧部署/旧快照；当前恒为 `null` | 统一 `snap.active_scheme ?? null` |

## 6. 已知未实现 / 不要用

| 项 | 现状（别这样用） | 替代 / 边界 |
| --- | --- | --- |
| **PC 镜像录制（已取消）/ Host 本机录制** | **PC 实时镜像录制已取消 / 不实施（2026-12-16），不作为当前路线**：没有镜像样本流/镜像路由/PC 镜像落盘，不得按旧设计接入或引用不存在的路由。**PC 端当前路线改为日志会话管理 + 归档 + Excel 导出**（新需求见 PC日志会话管理、[变量标注Excel导入导出](变量标注Excel导入导出.md)，由其他 Agent 落盘，未落盘/未集成前不要当作已有实现）。**已有可复用**：`history_sync.py`（PC 侧只读历史归档库）与独立 CLI `tools/sync_history_to_pc.py`（离线验证，未接 app/前端/Codex/MCP，未真机验收）；Edge `retention.py`/`retention_service.py` 保留/自动清理（默认启用，`archive_required=false` 有数据丢失风险）。`Workbench.record()` 仅 Edge 可执行，Host 本机 `record_start/stop`→422。 | 录制用 Edge 数据源（远端设备由 Host 代理或直连 Edge）；历史用 `/history/*`；PC 归档见 [PC端历史同步设计](PC端历史同步设计.md)、[PC同步CLI](PC同步CLI.md)；保留/清理见 [保留与归档策略设计](保留与归档策略设计.md)；PC 新方向见 PC日志会话管理、[变量标注Excel导入导出](变量标注Excel导入导出.md)（待集成） |
| **MCP HTTP / SSE** | 仅 stdio（每行一条 JSON-RPC 2.0）；无 HTTP/SSE transport、无 `/mcp` 路由、无官方 SDK/resources/prompts；**19 个 tools**（旧 16 + 标注只读 3 个：`smartcar_search_annotations`/`smartcar_get_annotation`/`smartcar_suggest_annotation`；写标注工具不注册）。 | `python -m smartcar_debug.mcp_server --base-url <网关> [--data-dir <与网关相同的数据目录>]`；`--check`/`tools/list` 探测；P2 文档与 [变量标注MCP接入.md](变量标注MCP接入.md) |
| **`history`/`mcp` capabilities** | `health.capabilities` 固定 15 项（含 `annotations`；v1.0 已加），永不含 `history`/`mcp`/`mcp_write`；`version=="1.0.0"`（旧 `"0.4.3"` 同理）不能代表功能存在。 | 实测 `GET /history/sessions?page=1&page_size=1`；`mcp_server --check` / `tools/list`；标注看 `capabilities` 的 `annotations` + `GET /annotations?limit=1`；按实际 HTTP 响应分支 |
| **变量级新鲜度（第三轮已落地，替换旧限制）** | `GET /latest` 每设备新增 `per_key`（`sampled_at_ms/age_ms/sequence/source_us/generation/session_id`）；`smartcar_read_values` 返回 per_key；`smartcar_write_parameters` 在批次开始与每项写前校验目标 key 的 `per_key.age_ms ≤ max_old_value_age_ms`（默认 5 s）并与当前 generation/session 一致；缺 `per_key`/无效/不匹配 → `STALE_VALUE`（旧网关一律拒写）。设备级 `stale` 仍不等于每 key 新鲜；只由写读回、从未采样的值 `per_key=null`。 | 单 key 新鲜度看 `per_key[key].age_ms`（null=无采样元数据，不要当 0）；写前先订阅并等新样本；旧网关需升级（不能靠旧网关自动写）；`age_ms` 是网关单调钟年龄，不含 MCU 采样/传输/时钟误差，真机未验证；见 P2 §5.3/§11.6 |
| **P0 F9 导入畸形输入** | 未修：`scheme_import` 的 `groups` 中某设备值非 list（如 `"oops"`）→ 静默 `[]`、200 丢组；`vofa.wave`/`log` 非 dict（如 `null`）→ 500。与“非法组 422”不一致。 | 导入前本地校验：`format=="smartcar-scheme"`、`version==1`、`scheme` 对象、`groups` 为 `{device:[group…]}`、`vofa.wave/log` 为对象或省略；畸形直接拒绝；500 做友好提示。重名 409 无 snapshot |
| **`vofa_save` 未知 scheme**（F10） | 传不存在的 `scheme`/`scheme_id` → 200，但静默写顶层；活动方案存在时 `GET /vofa.selection`/`device_schemes.vofa` 看不到（被遮蔽）。`select` 不能清空，空 keys→422。远端不能 `POST /vofa start`。 | 只传存在的活动 `scheme_id`；清空用 `vofa_save wave.keys:[]`；保存后回读校验；远端只读展示 `device_schemes.vofa` |
| **`origin` / 录制能力字段**（F14） | `origin` 恒 `manual`（自动录制也不传 `origin="auto"`）；`recorder.state()`/`/workspace.recording` 没有 `capabilities`。 | 不依赖 `origin=="auto"`；不读 `recording.capabilities`；需要判断历史直接探测路由 |
| **远端其他代理的错误语义**（F1 残余） | 仅 `/workspace` 保留 Edge 409；`/demand`、`/flash`、`/schemes/import`、`/schemes/export`、`/reconnect`、`/managed/recover`、远端 `/logs` 的任意 Edge 非 2xx 仍统一 **409+仅 detail**；`/history/*` 保留 Edge 状态码。`/logs` POST 校验错误统一 409。 | 这些端点不要按 409 做版本重试；读 `detail`，重新 `GET /workspace`，按通用失败处理 |
| **Flash 当成车端内容** | `/flash` 只是网关账本；无车端枚举/删除/恢复/擦除；无“切方案恢复参数”；`state` 不是车端核验。 | §3.4；只读展示账本 + `state` 两态；不要界面承诺恢复 |
| **VOFA 网关代发 LOG / FireWater** | `gateway_log:false`、`firewater:false`；LOG 仍插件 RawData UDP 9872；Edge 上 `POST /vofa`→403，Host 选中远端也不能 start。 | `gateway_wave` 只表示代码支持；实际仅 Host 本机+本地选中可 start；远端只读 `vofa` |
| **其它边界** | `temporary` 消费者不按客户端拆分；`/history/sessions/{id}` 忽略 `include_segments`/`recordings_dir`；`/recordings*` 不代理远端；`/schemes/import`、`/schemes/export` 的远端错误 409；`/workspace` 的 `write` 重试不做自动重放。 | 按实际响应/文档边界处理 |
| **MCP 撤权/审计/配额（第三轮收紧，仍非原子）** | 每项顺序：`_snapshot()` → 重读授权/审计/独立消费账本 → 实时绑定 → per-key 新鲜度 → 账本预占 → `write_attempt` → 发送；在 snapshot 期间撤权不发该 item。审计被删/截断/重置 → `AUDIT_HISTORY_LOST`（独立账本 `audit.jsonl.consumed.json`）；账本坏/不可读 → `LEDGER_CORRUPT`/`LEDGER_UNAVAILABLE`；`max_writes` 取 `max(审计 attempts, 账本 consumed)`。**残余**：最终复核/记账→网关执行仍非原子（需网关一次性令牌/共享锁）；审计+账本同时删除/回滚仍可能归零；默认写关闭。 | 不把撤权宣传为“即时绝对生效”；撤权后人工核对设备/审计；保护并备份授权、审计、账本；真实写入/MCP 外部客户端未验证 |
| **运行中低磁盘/写盘失败（第三轮已修，`recording-lowdisk`）** | 启动前 `free<min` 仍同步 `ValueError`；运行中跌破阈值 → `stop_reason="磁盘剩余空间不足"`，未写样本计入 `dropped`/`disk_dropped` 并写 `disk_low` gap、会话 `status="incomplete"`（不再静默 completed）；写盘失败 → `incomplete` + `disk_full`/`write_failed` gap；`disk_dropped` 在 `state`/session meta。软配额仍 `completed`/`quota_exhausted`。 | 以 `status/incomplete/dropped/gaps` 判断完整性，不要只看最后一帧或文件存在；见 P1 §6 |
| **History 大查询阻塞事件循环（第三轮高项，未修/修复中）** | `history_local()` 在 async 路由内同步解析 MCAP；大范围/无过滤/大 `max_points` 查询会长时间占用网关事件循环并占内存，期间 `/latest`、控制/心跳等其它请求可能被拖住，MCP query_history 同样受影响。 | 限定 `session_id/var_key/时间范围/max_points`；避免并发大查询/大 stats；UI 提示耗时；不要声称历史查询不影响实时性；见 P1 §7 第 1 条 |
| **`history_sync` 原型（第三轮已修完整性；仍未接产品）** | 跳过既有 MCAP 前须匹配本地 manifest SHA-256（或服务端摘要）；无服务端摘要时首次下载仍是 TOFU（`hash_verified=false`），manifest 缺失/无摘要不再按大小 skip，篡改会重下恢复，重下仍不符 → `HistorySyncIntegrityError`；`ok/complete` 不等于服务端认证，不能据此删板端原件。默认 `include_samples=False`（显式 True 才导 samples JSONL）；下载仍约 0.5 MiB/s；未接 `app.py`/前端/Codex/MCP/UI；已有独立 CLI `tools/sync_history_to_pc.py`（离线验证，未真机验收，见 [PC同步CLI](PC同步CLI.md)）。 | 仅作 PC 侧直连 Edge 归档库（当前 PC 归档路线基础）；manifest 无签名（同时改 manifest 可绕过）；首次下载无 hash 为 TOFU；不要自动化删除源文件；见 [PC端历史同步设计](PC端历史同步设计.md) |
| **未知 `device_id` / 跨 build 组数（第三轮已修）** | `scheme_*` 显式传不存在/非字符串 `device_id` → 422 `找不到设备`（不再 Host 本地 200；不写本机、不调 Edge；省略/空串仍走 F2 默认路由）；`groups_apply`/`_set_groups` 与 `scheme_import` 共用“每设备跨所有 build 合计 ≤32”上限，keep+new 超限 → 422 原子回滚；合计 ≤32 的跨 build 方案导出再导入保留 `build_id` 并成功。 | 省略或传 `/devices` 中存在的 key；显式本地设备 while remote selected 仍本地；组编辑把其他 build 保留组计入总量；见 P0 §1.4/§5.1；回归 `test_workbench_round3.py` 4、`test_p0_groups.py` 38 |
| **E2E 录制归属守卫（第三轮已修，未重新触真机）** | `record_start` 仅在明确 `active=true` + 新非空 `session_id` + `device_id` 匹配时建立本地 claim；停止前复核 active/session/设备 session/selected，被替换或 session 变则拒绝 stop；启动结果不确定（超时/5xx/畸形/缺 sid）不自动 stop，只读观测并 `cleanup.record_cleanup.decision="refused"`，可能需人工清理；协议无原子条件 stop。 | 真机故障注入/并发时序未验证；看 `record.ownership`/`stop_cleanup`/`cleanup.record_cleanup`；见 [E2E](E2E_Host_Edge.md) §4/§5/§7 |
| **变量标注 v1.0 已落地 / v1.1 延后（2026-12-16 14:5x）** | **v1.0 已落地**：数据层 `annotations.py`（+两项修复：COMMIT 失败回滚、`search(var_key=...)` 原生下推）、HTTP `annotation_routes.py` 已接主 app（health `capabilities` 15 项含 `annotations`）、前端单变量人工标注面板、MCP 3 个只读工具。**v1.0 不含**：数组/结构体批量、跨固件继承、标签管理增强、导入导出/团队共享/Excel、波形图例、AI 模型 API 配置/自动采纳（均 v1.1 延后）；无 Host↔Edge 标注同步/离线冲突/多版本矩阵、无独立只读 token/角色/force 令牌/独立写入开关/限流配额/独立审计；无录制快照/定义版本冻结（标注是查询时当前态）；`/suggestions` 仅可选内置启发式纯函数（不读文件、不调模型、不落库），不属主流程；MCP 写工具不注册；无 Codex 客户端集成。**若并行任务先落盘了 `annotation_io.py`/模板归组/继承辅助等模块，它们属 v1.1 预研且未接 HTTP/前端，v1.0 不包含，以实际源码与 lead 发布说明为准。** | 人工标注按 §3.6 走前端或 HTTP；把 `/suggestions` 当可选实验接口，不依赖它；AI/导入/批量等待 v1.1 与后续文档；不要调用不存在的端点或写工具 |

## 7. 验证状态：什么已测、什么还没

**当前工作树第三轮修复后已验证（✅，2026-12-16 04:0x/04:2x 复跑）**

```text
PYTHONPATH=gateway  python -m unittest discover -s tests -p 'test_*.py'
Ran 425 tests in ~105s       # 2026-12-16 04:0x 收尾复跑
OK (skipped=1)               # 此前 03:08 冻结基线为 329 项

Ran 822 tests in ~343s       # 2026-12-16 04:2x 并行任务继续增补后的全量
OK (skipped=2)               # 随后收集数仍在增长（约 898），最终以 lead 收尾复跑为准
```

- **条数口径**：截至第三轮审计账面为 **329 项（03:08，1 skip）**；第三轮修复后 **04:0x 收尾复跑 425 项 OK（1 skip，约 105 s）**——`test_history_round3.py` +11、`test_recording_round3.py` +9、`test_e2e_harness.py` 34→58（+24）、`test_history_sync.py` 37→45（+8）、`test_mcp_round3.py` +4、`test_workbench_round3.py` +4、`test_p0_groups.py` 36→38，以及并行新增 `test_annotation_mcp.py` 40 等；**04:2x 进一步全量复跑 822 项 OK（2 skip，约 343 s）**（`test_round3_regression.py` 已到 21、`test_retention.py`、`test_annotation_*`、`test_sync_cli.py`、`test_*_transport.py`、`test_history_query_runner.py`、`test_sample_stream.py` 等并行模块也在其中）。随后测试仍在增补（当前可收集约 898 项），**最终条数以 lead 收尾全量复跑为准**。
- 本清单相关模块的定向复跑（本轮文档 Agent，16 个测试文件）：**402 项 OK（1 skip，271.6 s）**，含 `test_p0_groups` 38、`test_workbench_round3` 4、`test_round3_regression` 21、`test_mcp` 42+`test_mcp_round3` 4、`test_e2e_harness` 58、`test_history*` 50+`test_history_sync` 45、`test_sync_cli` 69 等。
- 新增/更新回归：`test_history_round3.py` 11（时间区间统一 422/合法等值/空库/HTTP 映射）；`test_recording_round3.py` 9（运行中低磁盘/写盘失败/软配额保持/已写段 complete 但会话 incomplete）；`test_e2e_harness.py` 58（录制 claim/停止守卫/清理，纯函数+内存 fake）；`test_history_sync.py` 45（manifest 完整性/同长度篡改重下/默认不导 samples）；`test_mcp_round3.py` 4（snapshot 期间撤权不发第二项、设备 fresh 但 key 陈旧→STALE_VALUE、无 per_key 拒写、删审计不重置 max_writes）。
- 既有后端证据继续全绿：P0 方案/组/需求/重连/Flash/VOFA（`test_p0_*`、`test_flash_records`）、LOG 组、历史 50 项（`test_history` 23 + `test_history_audit` 16 + `test_history_round3` 11）、MCP 42+4、契约 22（`test_api_contract*`）。以上（除真机 E2E 段外）都是 **TestClient + 临时目录 + 模拟设备/内存 stub**，不是真机结论。
- 本清单作者另外实测：Host 本机 `record_start` → 422 `录制只能在数据源所属的 Edge 操作`；写作时（04:1x）`health.capabilities` 长度 14、P0/P1/P2 为 2026-12-16 04:2x 版。**14:5x 标注 v1.0 后 `capabilities` 为 15 项（含 `annotations`）；上面 04:0x/04:2x 的条数是标注 v1.0 落地前的历史快照，不代表当前全量，本文作者未重跑全量。**
- **2026-12-16 17:3x 发布后全量复跑（当前工作树，含 v1.0.0 + orphan-recovery hotfix）**：`Ran 964 tests in 185.978s` / `OK (skipped=2)`，exit 0（`_local/docs-caps/python-full.log`；发布时 961 tests + hotfix `test_power_recovery.py` 3 项）；以实际复跑为准。

**变量标注 v1.0（2026-12-16 14:5x 核对；仅标注相关，不代替全量回归）**

- **真实 `create_app` 集成**：`tests.test_annotation_integration`（`app-wiring` 维护；`Settings(...)` + 临时 `data_dir` + `TestClient`，覆盖 Host 回环、错误 Origin 403、Edge 配对 Bearer/actor、未配对 403、CRUD、搜索/`var_key` 分页、409/`force`、suggest 不落库与显式采纳、删除/修订/恢复）：**本文件作者 14:46 复跑 25 tests, OK**（unittest 20.9 s）。该测试用 `TestClient` 模拟 HTTPS 配对，不是真实 TLS socket。
- **路由/数据层/MCP 测试（据对应文档的实测，本文作者未逐项复跑）**：`tests.test_annotation_routes` **80 项 OK**、`tests.test_annotations` **57 项 OK**（[变量标注HTTP接入.md](变量标注HTTP接入.md) §9，http-router 实测）；`tests.test_annotation_mcp_wiring` **18 项 OK**（本文件作者 14:54 复跑，3.2 s，含真实 stdio 子进程）、`tests.test_mcp` 42、`tests.test_annotation_mcp` 40、`tests.test_annotation_source` 20（1 skip）（[变量标注MCP接入.md](变量标注MCP接入.md) §0，mcp-wiring 实测）。
- **本文 §3.6 与 quickstart 的实测**：在仓库外临时 `--data-dir` + 临时回环端口（`--mode host --demo --no-browser --port 18966`）启动当前工作树的真实网关，用 Windows PowerShell 5.1 + `curl.exe` 逐节执行 [examples/annotations/http_quickstart.md](../examples/annotations/http_quickstart.md) 的人工标注流程：health `capabilities` 15 项含 `annotations`、空列表、PUT 新建 r1、GET/中文 `query`/`tag`/`var_key` 搜索、PUT 编辑 r2、过期 `expected_revision` → 409 `revision_mismatch` + `existing`、`code-ai` 覆盖 `manual` 无 force → 409 `provenance_protected` → 用户确认后 body `force:true` → r3、revisions、DELETE r4（`deleted:true`，再删 `deleted:false`，GET 404）、删除后 restore r1（`expected_revision:0` → r5，内容回滚 manual）、revisions 5 条、suggest `persisted:false` 不落库及显式采纳（先 409 再 force → r6），以及空 patch 422、未知字段 422、全空内容 422、非法 `limit`/`var_key` 422 等。全程未触碰真实数据目录、8765 端口、串口/板卡/网络或模型。
- **前端**：据当前 `web/` 源码核对，`index.html` 已引用 `annotations.css`/`annotations.js`，变量列表有「标注」入口，面板含人工编辑/保存/重新加载/删除/修订历史与恢复，以及默认折叠的「AI 候选（可选次要功能）」；`force` 仅在 `window.confirm` 确认后发送；变量列表/Watch 列表展示标注中文名/单位/标签。**本文件作者未做真实浏览器交互验证**；[变量标注前端接入.md](变量标注前端接入.md) 记录 `web-ui` 的真实浏览器 E2E（临时 demo 网关 + headless Edge CDP）155 项断言通过（本文件作者未复跑）。
- **未做/不声称**：COMMIT 失败与 `var_key` 并发回归是源码级/测试注入（如 authorizer 拒绝 COMMIT）而非生产故障复现；真实 Edge 配对 token/TLS、真实浏览器、真实模型/Codex 集成、v1.1 延后项均未验证；标注不触设备，因此无额外真机结论。

**已真机验证（网关层，2026-12-16 02:49/03:0x；证据等级：一次性真机运行 + 脚本断言，不是 CI 回归）**

- **真实 HTTPS Host→Edge→E18 链路**：TLS/CA、`[pairing]` Bearer、`POST /edges` 加入、`devices/workspace/demand/latest/health`、只读多变量历史与 4 秒短录制均走通（见 [E2E §4](E2E_Host_Edge.md)、P1 §5.2/§8）。
- lead 02:49 修复后复跑：`var_keys=两个` → `series=2、total=132`；未知 session 404；`page=0` 422；短录制 513 样本、`dropped=0`、`gaps=0`（`_local/audit/real-hardware-e2e.md` 是 01:43 修复前旧报告，不能单独作为通过依据）。
- `tools/e2e_host_edge.py` 03:0x：只读 exit 0（已有 completed 会话 513 样本、两 series 428/85、1 个完整分段 35165 B；未知 session 404、page=0 422）；`--record-seconds 4` 新录 86 样本、两 series 各 43、0 gap、1 个完整分段 7536 B、临时 Watch 全释放、`workspace` 配置未变。该次真机短录制早于 e2e-owner 归属守卫修复；守卫只经 58 项纯函数/内存 fake 单测验证，**未重新触真机**（E2E §4/§6）。

**发布后真机增量（2026-12-16 18:38 烧录后；新 build 验证见 `f475-postflash` 报告，最终验收以 lead 汇总为准）**

- OrangePi 已安装 **v1.0.0** 并部署 orphan-recovery hotfix：真机 `health` 为 `version=1.0.0`、`capabilities` 15 项（含 `annotations`）；`annotations` 真机 HTTP 已验证。
- **旧 build `a7f996…` 时代真实测试**（`_local/audit/hw-round3-validation.md`）：10 分钟长录 605.193 s / 12102 samples / 0 drop / 0 gap / 11 完整段（MCAP 835,481 B，session `1573b349…` completed）；RAM 写 `test_instance.y=123456` 成功、随后写回 10 并 PERSIST 保存成功（`flash=saved`，Flash 账本 verified_this_boot）；**旧 build 的 Flash 冷启动恢复未证明**：3 种 USB 层复位均只使 USB 重新枚举/Edge 新 session，MCU `boot_id=000087b2da5b9aad` 未变，之后读到 123456/10 只说明 RAM 保留。
- **f475 已于 18:38 受控烧录并运行、Edge 已绑定 `43d6…`**：`f475187b… / c13d19ff… / 43d6cb3f…`（6861 变量）；仅写 `0x70000000..0x70016800`、未整片擦除；备份在 `_local/firmware-f475/`；旧 `a7f996…` 参数被跳过（`test_instance.y=2`、`a` 未恢复 32；旧参数扇区已被新 PERSIST 覆盖）；旧索引 `a046…` 保留未绑定；旧 `a7f996…/a046…` 时代结束。新 build 除烧录/读回/握手/绑定/日志目录导入（`sites=1`，`user/src/main.c:50`）外，`f475-postflash` 报告（`_local/audit/f475-postflash-validation.md`，19:14 定稿）记录：两次 nRESET 硬件复位后 Flash 恢复 123456 / 默认 2、LOG 16 条、5 s/90 s 新 build 录制 0 drop/0 gap 均通过；报告未覆盖的 10 分钟长录、断电/看门狗、Host 远端等仍待验证，最终验收以 lead 汇总为准。`E18/tmp` 仍为 f07f 重建状态，不要无 `-r` 增量构建。以上真机写入/长录属于旧 build 阶段，且**不是经 MCP 通道**。
- 真实 abrupt Edge reboot 后遗留的 orphan 历史会话已由 hotfix 标记 `incomplete`（`reconcile_orphaned_sessions`，见发布说明 §4.1）。
- MCP 客户端经真实 Edge/真机的工具调用、真实参数写入、断线/ACK 丢失/控制权竞争仍待验证；不要按“真机已解决”接入。
- 非真机但已用真实 loopback 集成验证：`tests.test_sync_cli` 69 项（含 6 个本地 HistorySync loopback 集成；仍不是真实 Edge/真机）。

**仍待真机 / 待真实 Edge / 待 Codex 验证（🧪）**

- **真实 Edge 409 注入与重试时序**：远端 `scheme_*` 默认路由在真实 409 下的端到端、Host 后台约 350 ms 轮询导致“409 后立即 GET 仍可能是旧 `edge_revision`”的时序、`bind` 的 `GET indexes`/`POST indexes/import` Edge 409 —— 仅源码/单测/进程内替身覆盖。
- **MCP 外部客户端 / 真实写入**：MCP 经真实 Edge/HTTPS + E18 的订阅/控制/历史/写入、真实参数写+读回、断线/ACK 丢失、控制权竞争、MCP 客户端（DeepSeek Harness 等）真实接入仍未验证；本清单/自动化只覆盖演示设备与回环 Host。MCP 的撤权窗口/审计账本/变量级新鲜度只在模拟/单元测试验证，**真机时钟/延迟未验证**。
- **变量标注的 Codex/浏览器/真实 Edge 路径**：本清单与 quickstart 只验证本机回环 + 临时 `data_dir`（`curl.exe`/PowerShell 5.1）与 `TestClient` 集成；Codex 插件未改未运行、未验证其标注调用；真实浏览器前端交互、真实 Edge HTTPS 配对下的标注请求、AI 模型/Codex 集成（已延期）与 v1.1 延后项均未验证。
- 真机 E18：32 路/1 kHz 长时间录制、10 分钟无人值守、断电残段、低磁盘/配额耗尽/长时多段轮转、真实 MCU 时间锚点精度、VOFA+ GUI 通道顺序、真机写入/Flash 读回、掉线重连时序；`/history/params` 真机成功形状、远端录制下载（Host 的 `/recordings*` 不代理远端）。
- 香橙派 B/C 完整部署与 Edge 服务实跑；`/logs` 真实目录/站点与 `SMARTCAR_LOGS=0` 部署差异；E2E 归属守卫的真机故障注入（并发新建/替换录制、启动响应丢失、MCU 复位）。
- Codex 插件本身：本清单未改/未运行插件；F1/F2/F7 的 UI 分支（409 重试、远端方案默认路由、`active_scheme ?? null`）及第三轮的 per-key 新鲜度展示、`/history/segments` from/to 已接线行为需 Codex 接入后验证。本文所有接口行为以“当前工作树”为准，旧部署请先探测。

**相关入口**：HANDOFF · [文档地图](README.md) · [P0 接口说明](后端-P0-接口说明.md) · [P1 接口说明](后端-P1-接口说明.md) · [P2 接口说明](后端-P2-接口说明.md) · 契约审计 · [源码 app.py](../gateway/smartcar_debug/app.py) / [workbench.py](../gateway/smartcar_debug/workbench.py) / [remote.py](../gateway/smartcar_debug/remote.py)  
**变量标注 v1.0**：[变量标注HTTP接入](变量标注HTTP接入.md) · [变量标注MCP接入](变量标注MCP接入.md) · [变量标注前端接入](变量标注前端接入.md) · [标注源码上下文接线](标注源码上下文接线.md)（原型）· [HTTP quickstart](../examples/annotations/http_quickstart.md) · [变量标注与标签设计](变量标注与标签设计.md)（历史正文 + 顶部实现状态）
