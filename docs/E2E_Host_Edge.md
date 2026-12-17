# Host → Edge 真机 E2E 脚本

本文对应 [`tools/e2e_host_edge.py`](../tools/e2e_host_edge.py)。它是每轮真机回归的“一条命令”冒烟脚本：在**当前工作树的临时 Host** 中加入真实 Edge，验证 HTTPS/CA/token、设备选择、实时状态和 Host→Edge 历史代理；默认只读，可显式开启 3–5 秒临时录制。纯函数与内存 fake 回归单测在 [`tests/test_e2e_harness.py`](../tests/test_e2e_harness.py)。

## 1. 运行前提

- 从仓库根目录 `D:\work\SmartCarDebug-E18` 运行；Python 3.11+，已安装 `fastapi`、`httpx`、`uvicorn`、`pyserial`、`pyelftools`（本机使用 `C:\Users\cuberforever\AppData\Local\Programs\Python\Python314\python.exe`）。
- **直连 Edge 的局域网 IP + 端口**：默认 `https://192.168.10.152:8765`。Host 只能监听回环，脚本使用进程内 `TestClient`，不占用 8765、不启动浏览器，也不接触现有 8765 Host 的数据目录。
- **CA 证书**：默认 `_local/pki/ca.crt`，必须能验证 Edge 服务端证书，且证书 SAN 包含实际访问的 IP/域名。脚本把 CA 同时交给预检 HTTPS 客户端和临时 Host 的 `remote_ca`，并检查 `health.remote_ca == true`。
- **pc-host token 文件**：默认 `_local/pki/pc-host.token`，内容为单行可见 ASCII 原始凭据（当前文件是 64 位十六进制 token，由 Edge 只保存 SHA-256）。脚本只读取、不打印、不出现在请求摘要/错误/JSON 中；不要把它放到命令行参数。
- Edge 在线，`/api/v1/health` 返回 `mode=edge`、`api_version=1`、`mcu_handshake=v2-direct`、`paired=true`。脚本会从 health 自动读取 `edge_id`（当前为 `car-01`；也可用 `--edge-id` 显式校验）。
- 设备在线且当前固件已有 `active_index`。**只读模式**允许没有 demand、没有历史会话；短录制模式会用 `watch_temporary` 临时触发 demand，因此只需要当前索引里至少有两个可读的 RW 标量变量（当前 6861 个变量索引满足）。
- 临时 Host 使用独立临时数据目录，退出时自动删除；会向 Edge 建立只读连接/UDP 订阅。短录制会在 Edge 上新增一个完成的录制会话和历史分段（不会自动删除历史，这是录制回归的预期产物）。

## 2. 一条命令

完整参数形式（默认只读）：

```powershell
$py = "C:\Users\cuberforever\AppData\Local\Programs\Python\Python314\python.exe"
& $py tools/e2e_host_edge.py `
  --edge https://192.168.10.152:8765 `
  --ca _local/pki/ca.crt `
  --token-file _local/pki/pc-host.token
```

由于默认值就是上面的地址与 `_local/pki` 路径，仓库根目录下也可直接：

```powershell
& $py tools/e2e_host_edge.py
```

短录制 4 秒（临时 watch，不创建/加载/删除方案，不改 watch/plots）：

```powershell
& $py tools/e2e_host_edge.py --record-seconds 4
```

其他可选参数：

| 参数 | 默认 | 说明 |
|---|---|---|
| `--record-seconds N` | `0` | `0`=只读；只接受 `3`–`5`（秒）。短录制通过临时 watch 触发，结束后自动释放并确认临时 demand 消失 |
| `--wait-seconds N` | `12` | 等待设备就绪、`/latest`、录制索引完成的超时 |
| `--alias NAME` | `e2e-harness` | 临时 Host 中车辆的显示别名，不影响 Edge 上的名称 |
| `--edge-id ID` | 自动读取 | 显式校验 Edge 的 `edge_id`；不匹配在预检阶段失败 |

退出码：`0` 成功；`1` 运行时/E2E 检查失败（含 Edge 预检、请求/响应/断言失败）；`2` 参数或本地文件无效（缺 CA/token、非法 `--edge`/时长、argparse 用法错误）；`130` 用户中断（仍会尝试停止录制/释放临时 watch，详见 `cleanup`）。运行时失败时 stdout 仍是单个 JSON 文档，包含 `failed_phase` 与 `error.phase/message/request/response`。

## 3. 检查内容

1. **Edge HTTPS 预检**（`edge_preflight`）：用 CA 验证 TLS、Bearer token 访问 `/api/v1/health`，校验服务/版本/角色/v2 握手/`paired=true`，校验或读取 `edge_id`。
2. **临时 Host**：把 `gateway/` 放到 `sys.path` 首位后导入当前源码（确认 `smartcar_debug.__file__` 位于当前工作树），以 `Settings(mode="host", remote_ca=CA, data_dir=临时目录, demo=False)` 创建应用，通过 FastAPI `TestClient` 启动完整 lifespan（含 `collect` 和 UDP 接收）。不启动第二个 8765 服务。
3. **加入与选择**：`POST /api/v1/edges`（endpoint/edge_id/alias/token）→ `POST /api/v1/workspace` `action=select`。token 只在内存/HTTPS Bearer 和请求体中使用，摘要中显示为 `<redacted>`。
4. **基础接口**：`GET /api/v1/health`、`GET /api/v1/devices`、`GET /api/v1/workspace`、`GET /api/v1/demand`、`GET /api/v1/latest`。检查 Host 的 `remote_ca=true`、设备为 remote 且在线、build/session/index 一致；`latest` 的 session 与 demanded 变量一致。
5. **只读空态**：
   - `demand.variables == {}` 时记录 `checks.demand.skipped_no_demand=true`、`checks.latest.skipped_no_demand=true`、顶层 `skipped_no_demand=true`，**不失败**，继续检查 devices/workspace/history。
   - 历史没有会话或没有双变量会话时，分别记录 `skipped_no_history` / `skipped_multi_variable_history`，仍继续做 404/422 错误契约检查。
6. **Host→Edge 多变量历史**（有历史或短录制时）：
   - 选择至少两个变量的历史会话（只读时用已有 completed 2 变量会话；短录制用新会话）；
   - `GET /api/v1/history/samples?session_id=…&var_keys=k1,k2&page=1&page_size=100&order=asc`，断言 `series` 恰好 2 项、`var_key` 集合等于请求的两个、两项 `count>0`；摘要记录各 series 的 name/count/min/max 等；
   - `GET /api/v1/history/segments?session_id=…`：至少一个完整、未损坏分段；检查 `history/sessions/{id}` 列表与详情；
   - 未知 session：`GET /api/v1/history/sessions/<随机 32 hex>` 必须返回 **404**；
   - `GET /api/v1/history/sessions?page=0`（经 Host 代理到 Edge）必须返回 **422**。
7. **短录制模式**（`--record-seconds 3..5`）：
   - 先确认 Host workspace 的远端 `recording.active` 为 false；已有录制在运行时于 `record_preflight` 拒绝并发，不发送 `record_stop`，也不会停止其他客户端的录制；
   - `GET /api/v1/indexes/{active_index}` 从当前索引选择两个**可读的 RW 标量**（优先 `s_now`、`clock_last` 等已知 RAM 计数器；避开数组/指针/Flash 文本区）；本次真机选到 `s_now` 与 `clock_last`；
   - 逐个 `action=watch_temporary, key=…, period=100`，等待 `/demand` 显示两变量且 consumer 含 `temporary`、等待 `/latest` 含两变量；期间按 4 秒间隔 `watch_renew` 续租；
   - `action=record_start` → 等待 `--record-seconds`（本次实测 4.000s）→ `action=record_stop`；每次命令都重新读取最新 Host workspace `base_revision` 与设备 `edge_revision/session_id`，遇 409 重取后重试一次；
   - **录制归属绑定（仅本次启动才可 stop）**：只有 `record_start` 响应是对象、`active=true`、`session_id` 为非空字符串且不等于启动前基线 `recording.session_id`、`device_id` 匹配 Host 目标设备（或省略）时，才建立本次录制的 claim，并记录在 `record.ownership`：`client_id`、`request_id`、`host_device_id`、`device_session_id`（启动命令使用的设备/MCU session）、`recording_session_id`、`baseline_session_id`。缺少任何一项、响应丢失、5xx、畸形 2xx 或返回的 session 与基线相同，都视为**无归属**，不进入自动停止；
   - **停止前复核与安全拒绝**：正常 `record_stop` 与 `finally` 清理都走同一个守卫——重新读取 Host workspace 与 devices，在生成停止命令所用的同一份快照上校验“发起者=本脚本 `CLIENT_ID`、Host 设备=本次目标设备、`recording.active=true`、`recording.session_id` 等于本次启动的 recording session、Host 设备/MCU `session_id` 等于启动时绑定的 session”全部成立。只有守卫结论为 `decision="stop", allowed=true, code="owned_current_recording"` 才 POST `record_stop`；否则不发送任何停止请求，并在 `cleanup.record_cleanup`（正常停止时为 `record.stop_cleanup`）写明：
     - 当前 active 录制是其他 session（已被其他客户端替换/新建）→ `decision="refused", code="recording_replaced"`，含 `expected_recording_session_id` 与 `observed_recording_session_id`；
     - 设备/MCU session 变化（复位/重连等）→ `decision="refused", code="device_session_changed"`，含 `expected_device_session_id` 与 `observed_device_session_id`；
     - 录制已非 active → `decision="noop", allowed=false, code="not_active"`（无需且不发送停止）；
     - 目标设备缺失/离线/未就绪、Host 选中设备变化、workspace/recording 不可读、claim 发起者或设备不匹配 → 对应 `refused` code（`device_missing` / `device_unavailable` / `device_not_selected` / `workspace_unavailable` / `recording_state_missing` / `claim_originator_mismatch` / `claim_device_mismatch`）。
   - **停止结果校验**：`record_stop` 必须明确返回 `active=false` 且 `session_id` 等于本次 `recording_session_id`；否则报 `stop_not_confirmed`（`active` 非 false）或 `stop_session_mismatch`（session 不一致），`record_stopped=false`。Host 代理覆盖后的 `device_id` 才是 Host 设备键；workspace 中 Edge 原始 `recording.device_id` 只是 Edge 本地设备键，仅作观测证据（`observed_recording_device_id`），不与 Host 设备键比较，也不凭它判定归属。
   - **启动响应不确定/无归属时拒绝自动停止**：`record_start` 请求失败且状态不是明确 4xx（传输异常/无 HTTP 响应、5xx、或 2xx 响应畸形），或 `active=true` 但缺少可绑定的 `session_id` 时，只在 `cleanup.record_cleanup` 中记录拒绝并做一次**只读** `GET /api/v1/workspace` 观测：`cleanup.ambiguous_record_start=true`、`record_stop_attempted=false`、`record_stopped=false`、`record_cleanup={"decision":"refused","allowed":false,"code":"unowned_ambiguous_start"|"start_response_without_ownership","message":…,"reason":…,"note":…,"observation":{…}}`；`observation` 记录 `readable`、`baseline_recording_session_id`、`recording`（recorder 摘要）、`new_active_recording_observed`、`note`。**此时不发送 `record_stop`**：Host/Edge 的录制状态没有发起者字段，无法证明基线之后的新 active 录制属于本次启动；猜测性停止可能停掉另一客户端刚创建的新录制。如确有本脚本遗留的短录制，需人工核对 Edge 当前录制后，在 Edge 页面/客户端手动停止。
   - 明确 4xx（含 409 重试后仍 409、422“已有录制会话”）视为未启动：`record_cleanup={"decision":"not_started","allowed":false,"code":"start_rejected",…}`，不发送 `record_stop`；HTTP 200 但 `active` 非 true 记 `code="start_not_active"`，同样不发送停止。
   - 等待 Edge 写入线程完成历史索引（会话 `status=completed`、`active=false`、`samples>0`），再校验 sessions/samples/segments 与 404/422；
   - **无论成功或失败**，在 finally 中逐个 `watch_temporary(period=None)` 释放自己的临时 watch，复查 `/demand` 不带任何剩余 `temporary` consumer（基线无需求时 `variables` 回到空），并比较 workspace 的 `watch/plots/favorites/active_scheme/schemes/groups_revision` 基线摘要，确认没有被改动；结果见 `temporary_watch` 与 `cleanup.temporary_watch`。
   - 失败路径的清理只会停止“本次启动且仍为同一录制”的会话；归属守卫拒绝或清理请求失败时，结果保留在 `cleanup`（`record_stop_attempted` / `record_stopped` / `record_stop` / `record_stop_error` / `record_cleanup`）且不覆盖主错误。守卫拒绝时正常停止流程也会以 `record_stop` 阶段失败退出并保留 `record.stop_cleanup`。

## 4. 2026-12-16 真机验证记录

环境：Edge `https://192.168.10.152:8765`，`car-01`，v0.4.3，TLS + `pc-host` token；MCU session `13a859ce74214d44b1c6fbded5df1b8f`；Edge 当时 `active_scheme=None`、`watch={}`、`plots={}`、`demand={}`（F7 删除活动方案后的预期状态）。

- **只读**（约 03:02，退出码 0）：`skipped_no_demand=true`；Host health `remote_ca=true`；devices 在线且 `sample_state=idle`；workspace 无需求；使用已有 completed 会话 `0c4b96a99c684a9c89a5671c665e9609` 验证 history：sessions=3、样本 513、两 series（`s_active[0]` 428、`s_active[1]` 85）、1 个完整分段 35165 B；未知 session 404；page=0 422。未等待 `/latest`（无 demand）。
- **短录制 4 秒**（约 03:03，退出码 0）：
  - 选中的临时变量：`fab1a91c76820e2b1c06b3b385013462`（`s_now`）与 `26e1f16dd01bcfb9bedc419a3b0e1a2a`（`clock_last`），period 各 100 ms；demand consumers 均为 `temporary`；`/latest` 同时含两变量；
  - 新会话 `8ee2cdab65c64a09a01917cfb36354ee`：`completed`、`incomplete=false`、86 samples、duration 4378 ms、1 个完整分段（7536 B）；`var_keys` 两 series 各 43 个样本，无 gap/missing/corrupt；
  - 录制前后 `record.active` 由 true→false；`watch_temporary(period=None)` 逐个释放后 `entries_after_release={}`、`demand_after_release.count=0`、`temporary_demand_remaining=[]`；`workspace_config_unchanged=true`（`watch/plots` 仍为空，`active_scheme=None`）；未知 session 404、page=0 422。
  - 运行后复查 Edge：workspace revision 仍为 17，`recording.active=false`，`demand_vars=0`，`watch={}`、`plots={}`；历史新增上述会话（86 samples），无历史删除。
- 当轮单测：`tests.test_e2e_harness` **34 项通过**（当轮仅纯函数，不触板/网络/TestClient）；第三轮审计后已扩充为 **58 项**，见 §7。

### 第三轮审计修复（2026-12-16，未重新触真机）

审计问题：旧实现在 `record_start` 响应不确定后，只按“基线无录制 + 出现新 active session”就 best-effort 发送一次 `record_stop`；若该 active 录制其实是另一客户端随后创建的新录制，会被误停。旧 `finally` 清理也不复核当前 session 是否仍是本次启动的录制。

- 已移除上述 best-effort stop；启动结果不确定/无归属时只读观测并拒绝自动停止（`cleanup.ambiguous_record_start=true`、`cleanup.record_cleanup.decision="refused"`、`code="unowned_ambiguous_start"` 或 `"start_response_without_ownership"`、`record_stop_attempted=false`、`record_stopped=false`）。
- 正常停止与 `finally` 清理统一改为基于 claim 的停止前复核（`recording_stop_verdict` / `_stop_owned_recording`）：只有仍为本次 `recording_session_id` 且设备/MCU session 未变时才发 `record_stop`；被替换、session 变化、已非 active、状态不可读等一律不停止并在 `record_cleanup` 给出 `code`。
- 本修复仅以 `tests.test_e2e_harness` 的纯函数与内存 fake 回归验证（无真机、无 TestClient、无网络/串口）；真机短录制与故障注入不在本轮执行范围，见 §6。
- 本轮收尾验证：`tests.test_e2e_harness` **58 项通过**；全量 `python -m unittest discover -s tests -p "test_*.py"` 在 **04:0x 收尾复跑为 425 项（1 skip，OK）**。随后并行任务仍在增补测试（`test_annotation_routes` / `test_retention` / `test_spi_transport` / `test_uart_transport` / `test_sync_cli` / `test_history_query_runner` 等），条数已远超 425，**最终以 lead 收尾全量复跑为准（425+）**；本次运行前序轮次中由并行编辑引起的 `test_history_sync` / `test_mcp_round3` / `test_annotation_mcp` 瞬时失败在 04:0x 复跑时均已恢复通过。

执行记录中的 session/计数为当次运行快照；每轮边缘状态（MCU 复位、其他客户端并发操作、历史增长）会变化，脚本按本轮实际值和 phase/response 报告。

## 5. 安全边界

- 只调用：Edge `GET health`；Host `GET health/devices/workspace/demand/latest/indexes/{digest}/history/*`；Host `POST edges`（加入）；Host `POST workspace` 且 `action` 仅限 `select`、`watch_temporary`、`watch_renew`、`record_start`、`record_stop`。
- **不调用**任何参数写入 `write`、Flash/持久化保存、`control/release`、`connect`、`managed/recover`、`reconnect`、`schemes/*`、`vofa`、`indexes/elf`/`indexes/import`；不重启板子、不写 MCU 参数或 Flash、不改产品源码/既有测试/前端/E18、不 Git commit。
- 默认只读不发送任何 workspace 变更，除 `select` 只改临时 Host 自己的选择；不向 Edge 发临时 watch。只有显式 `--record-seconds` 才发 `watch_temporary`/`record_start` 等；临时 watch 限定在当前设备当前索引的两个普通 RAM 标量、100 ms、最长 5 秒录制，结束时释放，且不触碰持久 watch/plots/方案。
- token 仅经文件读取进入内存；请求摘要中 `token` 为 `<redacted>`，最终 JSON 再做一次递归脱敏；错误文本不包含 token 值；请求摘要不含 `Authorization` 头。临时 Host 数据目录在临时目录，运行结束删除，不触碰 `_local/host`、`.smartcar` 或现有 8765 Host。
- **录制归属与停止安全边界（第三轮审计后）**：
  - 归属是**本次运行本地**的 claim：`record_start` 明确返回 `active=true` + 新的非空 `session_id` 时，绑定 `client_id`（`e2e-host-edge`）、`request_id`、Host 设备键、启动命令使用的设备/MCU session、`recording_session_id` 与启动前基线 session，写入 `record.ownership`。Host/Edge 的 recorder 状态没有发起者字段，因此脚本不声称服务端已记录 owner，也不把 `origin="manual"` 当作归属。
  - 只有 `recording_stop_verdict(claim, workspace, devices, key)` 在**停止前同一份新鲜快照**上给出 `decision="stop"`（`recording.active=true`、`recording.session_id==claim.recording_session_id`、`workspace.selected==key`、目标设备在线/就绪且 `device.session_id==claim.device_session_id`、claim 的发起者/设备匹配）时，才 POST `record_stop`。任何不满足、无 claim、或状态不可读都只拒绝/跳过并报告，不做破坏性操作。
  - 已被其他客户端替换为新录制（session 不同）时拒绝，`code="recording_replaced"`；设备/MCU session 已变时拒绝，`code="device_session_changed"`；已非 active 时 noop（`not_active`），均不发 `record_stop`。停止响应还需 `active=false` 且 `session_id` 等于本次启动 session，否则报 `stop_not_confirmed` / `stop_session_mismatch`。
  - **启动响应不确定时**（传输失败/无 HTTP 状态、5xx、2xx 畸形、`active=true` 缺 `session_id`）：因无法证明当前 active 录制属于本次启动，**拒绝自动停止**；只读观测并报告到 `cleanup.record_cleanup`，不发送 `record_stop`。该情况下若本脚本确实遗留了录制，需要人工确认后手动停止；这是有意的安全取舍，不是自动清理失败。
  - **残留竞态/非原子性**：协议没有 `record_stop(recording_session=…)` 之类的条件停止参数，且 Host workspace 的 `recording` 来自远程轮询快照（最多约一个轮询周期延迟）。守卫把校验缩到“生成停止命令所用快照 → POST”的窗口，POST 后再校验响应 session，但仍无法原子消除“最后一次复核之后、POST 到达 Edge 之前，录制被停止并由其他客户端新建”的极小窗口；彻底消除需要产品侧给录制加 owner/session 条件停止（本轮不改产品源码）。同理，启动响应丢失后脚本不会猜测停止，因此该窗口内可能留下需要人工清理的短录制。
  - **不再使用 `recording.device_id` 判定归属**：Host workspace 的 `recording` 是 Edge 原始状态，其 `device_id` 是 Edge 本地设备键（例如 `serial-…`），不是 Host `edge-…` 键；只作为观测字段 `observed_recording_device_id`，归属设备以 Host `selected` / claim 的 `host_device_id` 为准。
  - 本轮修复不改变只读边界与允许动作集；未新增任何写 MCU/Flash/控制/方案接口调用，未重启板子、未写 MCU、未改产品源码/前端/E18。
- 其余并发/失败路径保护：发现 `recording.active=true` 时在 `record_preflight` 失败，不停止他人录制；`record_start` 结果不确定或无归属时按上条拒绝自动停止。若 MCU 在短录制中复位/换 session、磁盘配额不足或临时 watch 被外部清除，脚本不会无限重试：只对仍能确认属于本次启动的录制发送停止、释放已添加临时 watch，并以具体 phase/请求/响应失败退出；无法确认归属时保留现场并报告 `cleanup.record_cleanup`。

## 6. 已知不覆盖

- **B 路径（浏览器直访 Edge 页面）**、前端 UI、移动端/800×480 布局、VS Code 插件、WebSocket 帧和静态资源都不在本脚本范围。
- **MCP 写/控制类工具**（参数写、Flash、控制权、订阅/会话管理、审计写入等）不覆盖；本脚本也不充当完整安全/权限测试，错误 token/错误 CA/跨源/重放等负向用例未纳入常规运行。
- **长时间录制**（超过 5 秒，或磁盘配额/分段轮转/长时间稳定性）、掉电恢复、Edge 重启、MCU 复位、拔板、串口重连、UDP 丢包/断网注入、低磁盘/配额耗尽均不覆盖。
- 不测试 AXF 索引导入/`--watch-elf`、方案创建/加载/删除/同步、历史数据全部字段/分页全量、LOG 事件/参数历史/统计、`/history/events`、`/history/params`、`/history/stats`、录制下载和图像链路。
- 不验证 Linux/OrangePi 服务部署、权限、防火墙、其他端口或反向代理；默认直连目标 IP。
- 短录制依赖当前活动索引至少有 2 个可读 RW 标量；若索引只有只读文本/数组变量，会在 `temporary_watch_index` 明确失败而不是回退到写操作或改方案。
- 只读历史的双变量检查使用 Edge 已有 completed 会话；若历史为空/没有双变量会话，脚本记录 skip 而非失败（此时 404/422 错误契约仍检查）。
- **录制归属守卫的真机故障注入未覆盖**：启动响应丢失/5xx/畸形、另一客户端并发新建或替换录制、MCU 复位/重连导致设备 session 变化、`record_stop` 响应丢失或 session 不一致等场景，仅由 [§7](#7-单测纯函数--内存-fake-回归) 的纯函数与内存 fake 单测覆盖；本轮未重新运行真机短录制，未验证真实 Edge 多客户端并发时序。
- **服务端 owner/租约与原子条件停止不覆盖**：产品协议没有 `record_stop` 的 recording-session 条件参数，也没有录音归属字段；本脚本的守卫是客户端 best-effort（停止前复核 + 停止后校验），不能消除“最后一次复核后、POST 到达 Edge 前录制被替换”的极小竞态窗口，也不能在启动响应丢失后自动判断归属（此时有意不自动停止，可能需人工清理遗留短录制）。
- Host workspace 的 `recording` 来自 Edge 轮询快照，存在最长约一个轮询周期的可见性延迟；测试未注入该延迟下的并发时序。

## 7. 单测（纯函数 + 内存 fake 回归）

```powershell
& $py -m unittest tests.test_e2e_harness -v
```

当前 `tests.test_e2e_harness` 共 **58 项**：原有 34 项纯函数测试保持不变；第三轮审计新增 24 项录制归属/清理回归，全部不触真机：

- `RecordingStartClaimTests`（3）：`record_start_claim` 正确绑定发起者/请求/Host 设备/设备 session/recording session/基线；响应丢失后的 `None`、缺 `session_id`、`active` 非 true、session 等于基线、device_id 不匹配、绑定缺失均不产生 claim；`start_failure_is_ambiguous` 仅把明确 4xx 视为非歧义。
- `RecordingStopVerdictTests`（7）：`recording_stop_verdict` 仅在“同一 active 录制 + 设备/MCU session 未变 + 本脚本发起者 + 目标设备匹配”时允许停止；无归属/claim 不完整、已非 active（noop）、被其他客户端替换（`recording_replaced`）、设备 session 变化（`device_session_changed`）、workspace/recording 不可读、设备缺失/离线/非 remote、选中设备变化均拒绝；Edge 本地 `recording.device_id` 只作观测证据、不误判为不匹配。
- `RecordingCleanupFlowTests`（14，全部用内存 `FakeRecordHost`/`FakeResponse`，无 TestClient/网络/串口/真实 Host）：启动响应丢失但实际已启动 → 不发 `record_stop`、`ambiguous_record_start=true`、`refused/unowned_ambiguous_start`；启动响应丢失后另一客户端新录制 → 不发 `record_stop` 且观测到新 session；`active=true` 缺 `session_id` / 2xx 畸形响应 → 不停止且 `start_response_without_ownership` / `unowned_ambiguous_start`；明确 422 拒绝 → `start_rejected` 且不误标歧义；确认归属后失败清理 → 仍为同一录制时正常停止（`owned_current_recording`、`record_stopped=true`）；清理前被其他客户端替换 → `recording_replaced` 且零 `record_stop` POST；清理前设备 session 变化 → `device_session_changed` 且零 POST；清理时目标设备被取消选中/离线/缺失 → `device_not_selected` / `device_unavailable` / `device_missing` 且零 POST；正常停止阶段被替换 → 拒绝、零 POST、`record.stop_cleanup` 记录；正常完整流程 → `record.ownership` 绑定、`record_stop` 的 session 与启动一致、历史校验通过；`record_preflight` 已有他人录制 → 不加入、不发任何 POST；停止响应 session 不一致 → `stop_session_mismatch`；停止响应仍 active → `stop_not_confirmed`。
- 原覆盖仍保留：`--edge` HTTPS 规范化/拒绝危险输入、`--record-seconds` 3–5 秒约束、token 解析/脱敏/不泄漏、Edge health 校验、录制命令同时携带 Host/Edge revision 与 session、临时 watch 变量选择（只选可读 RW 标量、避开数组/指针/Flash/非可读）、workspace 配置摘要、历史会话选择、双 series 校验及错误样例、recorder 摘要字段过滤。

测试不导入 TestClient、不启动真实 Host、不访问网络、不打开串口、不接触真实 Edge 或 MCU；内存 fake 只模拟 Host 的 `/api/v1/workspace`、`/api/v1/devices` 与历史查询响应。
