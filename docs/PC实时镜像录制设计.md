# PC 在线镜像录制设计

> ## ⛔ 已取消 / 不实施（2026-12-16）
> **PC 实时镜像录制（PC live mirror）已取消，不作为当前路线，也不在计划中实施。本文件仅保留历史设计/协议参考，不得据此实施 `/api/v1/mirror/*`、`[mirror]` 配置、镜像 hub/客户端或 PC 镜像落盘。**
> **当前路线**：PC 端改为**日志会话管理 + 归档 + Excel 导出**。新需求文档见 PC 日志会话管理、[变量标注 Excel 导入导出](变量标注Excel导入导出.md)（由其他 Agent 落盘；未落盘/未集成前不要当作已有实现，也不要引用不存在的路由）。
> 已有可继续使用：`history_sync.py` 与 `tools/sync_history_to_pc.py`（PC 侧只读历史归档，已实现并离线验证、未真机验收）、Edge `retention.py`/`retention_service.py`（保留与自动清理，默认启用）；`sample_stream.py`/`tests/test_sample_stream.py` 仅保留为独立 SCSF 协议原型，不接入产品。下文为取消前的历史设计正文，未改动。

2026-12-16 ｜ SmartCarDebug-E18 ｜ 状态：**设计稿，当前未实现** ｜ 范围：本文只新增设计文档，不改源码/测试/前端/E18，不 Git commit。

> 本文回答“录制是否要放到 PC、怎样在不替换 Edge 本地录制的前提下增加可选的 PC 在线镜像”。结论是：**Edge 本地录制仍是唯一权威；PC 只在 Edge 录制之外保留一份可缺失的在线副本。当前仓库没有实现这条链路**——没有接入产品的镜像路由、镜像配置、镜像 hub/客户端或镜像测试（`sample_stream.py` 只是独立 SCSF 原型）；`history_sync.py` 仍只是历史归档客户端。文中除明确标注“实测”的 PC 合成写入基线外，性能数字都是估算/预算，不是香橙派或真机结论。

关联阅读：[PC 端历史同步 / 归档设计](PC端历史同步设计.md)、[后端 P1 接口说明](后端-P1-接口说明.md)、[Codex 后端接入清单](Codex-后端接入清单.md)、[E2E Host → Edge](E2E_Host_Edge.md)、[样本流协议原型](样本流协议原型.md)（独立原型；与本文关系见 §2.2、§8）。

---

## 0. 结论速览与硬边界

### 0.1 结论速览

| 问题 | 结论 |
| --- | --- |
| 录制放在 PC 是否更合适？ | **不替换、不迁移、不并列权威。** 只有 Edge 能持续接收 MCU 实时样本、维护录制会话/事件/调参索引并写入权威 MCAP；PC 位于桌面/局域网侧，适合做历史归档、离线分析、长期保存，以及本文讨论的**可选在线副本**。 |
| 本文设计什么？ | 可选的 **PC 在线镜像录制（PC live mirror）**：Edge 正在本地录制时，把“Edge 录制已接收的样本”按会话/序号/时间戳复制一条只读流给 PC，PC 在**自己的目录**写出同格式 MCAP + 清单/缺口记录。 |
| 推荐的架构？ | **PC 主动拉取（HTTPS 长轮询 + 游标）**：Edge 侧维护有界回放环，PC 只在准备好落盘后请求下一批；下一请求的 `cursor` 即确认；断线/环溢出显式记 GAP。**MVP 不新增 WebSocket/SSE/UDP 数据通道，不新增 `/api/v1/stream`。** 详见 §1。 |
| 镜像会不会新增采样需求？ | **不会。** 镜像只订阅当前 Edge 录制会话的 `recorder.demand`（已经为权威录制选中的变量与周期）；不调用 `configure()`、不新增 consumer、不占用 MCU 槽位/组、不改变周期，也不镜像 watch/plot/MCP/VOFA 额外带来的样本。 |
| PC 镜像是否可能比 Edge 更完整？ | **正常无丢弃时不会；边界情况下镜像可能短暂多留，但永远不作为权威、也不得反向覆盖。** 镜像数据路径是 Edge 录制已接收样本路径的派生副本：Edge 已入队但随后因配额/磁盘/写错误丢弃的极少数样本可能仍在镜像里；长度和缺口只代表“镜像副本”的状态。Edge 的 `samples/dropped/gaps/events`、会话、分段与 MCAP 始终是官方记录，两边不一致时以 Edge 为准，PC 只记录自己的差异。 |
| 现在能直接用吗？ | **不能。** 当前未实现：无 `/api/v1/mirror/*` 路由、无 `[mirror]` 配置、无镜像 hub/ring、无 PC 镜像客户端/写入器、无相关测试；`health.capabilities` 为 15 项（含 v1.0 的 `annotations`，仍无 mirror 项）；`history_sync.py` 只是归档原型。实施顺序见 §6。 |
| 如果只做一件事，先做什么？ | 先做 §6.2 的**只读低速率 8ch×100Hz 镜像**：Edge hub + 有界 ring + `status/tail` 只读接口 + PC 客户端/写入器 + 单元/契约测试；不接 UI/Codex、不做压缩、不补齐。通过后再做 32ch×1kHz（§6.3）。 |

一句话：**Edge 负责“录得全、录得对”，PC 镜像只负责“在另一台机器上尽早留一份副本，并诚实标出副本缺了什么”。**

### 0.2 强制不变式（设计约束，实施时逐条验收）

- **I1 Edge 唯一权威。** Edge 本地录制、历史索引、`/history/*` 查询和 MCAP 文件不因镜像改变；镜像不能写回 Edge、不能替换 Edge 文件、不能修改 Edge 的会话/缺口/统计。
- **I2 不新增 MCU 需求。** 镜像集合 ⊆ 当前录制会话的 `recorder.demand`；不新增 `mirror` consumer，不调用 `configure()`，不改变有效周期/槽位/组/采样率，不触碰 MCU 协议。没有 Edge 录制就没有镜像。
- **I3 不阻塞、不拖慢权威录制。** 镜像只做非阻塞复制；独立于 `Recorder.queue`/写线程；镜像慢、断、满、异常都不得让 `Recorder.feed` 阻塞/抛错或改变其丢弃行为。镜像可用性优先让位于 Edge 录制。
- **I4 既有 API 不变。** 不修改 `/api/v1/latest`、`/api/v1/workspace` 快照、`/api/v1/events`、`/api/v1/recordings/{filename}`、`/api/v1/history/*`、`/workspace.recording`/`recorder.state()` 的现有字段与语义；镜像只用独立只读命名空间（§5）。不得把镜像状态混入现有录制计数。
- **I5 存储隔离。** PC 镜像写自己的目录/文件，不写 Edge 的 `data_dir/recordings` 或 `gateway.sqlite3`，不混入 `history_sync` 的权威归档目录；不覆盖、不删除 Edge 历史。
- **I6 缺口诚实。** 缺失样本只记 GAP（或保持为空），**绝不零填充、前向填充、插值或伪造样本**；重复样本按身份去重，不做“后写覆盖”。缺口是副本状态，不等于 Edge 录制缺失。
- **I7 控制权不变。** Edge 录制的启动/停止仍只由既有 `record_start`/`record_stop`（`Workbench.record()`，仅 Edge）控制；镜像接口只读，不能启动/停止/重配 Edge 录制。PC 停止镜像只是本机停止拉取，Edge 录制继续。
- **I8 默认关闭、最小权限。** Edge 与 PC 两侧开关都默认关闭；镜像路由要求 HTTPS + 配对 token（局域网）并受允许列表限制；token 不进日志/清单/URL；TLS 校验不降级、不跟随重定向、不走环境代理。

### 0.3 现状核对（设计所依据的事实）

| 事实 | 当前证据（源码符号/文档；行号可能随并行修改漂移） |
| --- | --- |
| 录制只在 Edge | `Workbench.record()`：`if self.settings.mode != "edge" … raise ValueError("录制只能在数据源所属的 Edge 操作")`；Host 本机 `record_start/stop` → 422。 |
| 样本入口 | `Workbench.samples()` 每轮从 `unit.backend.samples()` 取样本，依次喂 `EdgeStreams.publish`、`Recorder.feed`，再更新 `unit.last/history` 并广播给 `bench.clients`（`workbench.py` 约 L1387-1420）。 |
| 权威录制 | `Recorder.feed()` 按 `self.demand` 过滤后入 `Queue(maxsize=128)`，写线程 `_run()` 写 MCAP 并维护 History；队列满记 `queue_full` gap；配额/磁盘另有 gap 与 `quota_dropped`/`disk_dropped`（`recording.py`）。 |
| 样本身份 | 样本元组 `(variable.key, sequence, source_us, value)`；真实串口下 `GROUP_SAMPLE` 的 `sequence/micros` 由同一组内变量共享（`serial_device.py` `_group_sample`）；`generation` 随每次重配递增并清空组序号（`_configure_groups`）；Mock 设备是每变量独立序号。 |
| MCAP 时间 | `Segment.sample()` 用 `source_us * 1000` 作为 `log_time`/`publish_time`（MCU 单调微秒，不是墙钟）；会话锚点 `source_anchor_us`/`epoch_anchor_ms` 由 `History.register_segment()` 落在会话行；`time_ms = epoch_anchor_ms + (source_us - source_anchor_us)//1000`，`time_estimated` 区分已登记锚点与推定锚点。 |
| 现有实时通道 | `EdgeStreams`：`SCV1` UDP，1200 B/包、16 B HMAC、36 样本/包，TTL `client_ttl=6.0 s`，2 s 续约；无 ACK/重传/回放，丢包只记 `udp_gaps`，样本在 Host 侧 `deque(maxlen=8192)` 易失缓存。用于 Host 实时显示。 |
| 现有 UI 流 | `/api/v1/events` WebSocket：UI 状态/样本/图像扇出；只查 Origin，不做 Bearer 配对校验；`Client` 控制队列 32、数据 `deque(maxlen=8)`，`overrun` 后关闭 1013；无会话游标/重放。 |
| 历史查询 | `/history/*` 按需扫描 MCAP 全量解析；PC 合成基准：32ch×1kHz×10 s 单次 samples/stats 约 2.0–2.35 s、峰值 218–244 MiB；60 s 外推约 12–14 s、1.3–1.45 GiB，且 Edge 路由同步执行会占用事件循环（`_local/audit/perf-bench.md` §4.1）。**不能拿它当实时流。** |
| 归档原型 | `history_sync.py` 是 stdlib-only、按需分页拉 `/history/*` 并下载 MCAP 的 PC 归档库；默认不拉 samples；不产实时流；不启动/停止录制；不接 app/前端/MCP（`PC端历史同步设计.md` §0/§6）。 |
| 健康/能力 | `health.capabilities` 固定 15 项（`app.py` `health()`；含 `annotations`），不含 history/mirror；Codex 清单明确“PC 镜像录制未实现”。 |

> 说明：本轮其他并行子任务仍在推进（例如 `sample_stream.py` 样本流原型、历史归档加固）。本文以 2026-12-16 04:0x 工作树核对；实施前应重新核对符号与测试基线。**本文档本身没有修改任何源码或既有文档。**

---

## 1. 架构选择：Edge 推送还是 PC 拉取

### 1.1 候选方案

**A. Edge 主动推送（WebSocket）**：PC 作为客户端连 Edge 的新 WebSocket（复用现有 HTTPS 端口、TLS/配对），Edge 持续 `send_bytes()` 二进制批次；PC 通过同一连接发 ACK/credit；断线重连带 cursor。  
**B. SSE（Server-Sent Events）**：PC 订阅 `text/event-stream`；文本流需 base64 或逐行 JSON，ACK 只能另开 HTTP；断线靠 `Last-Event-ID`。  
**C. Edge → PC UDP 分块（复用 `SCV1` 思路）**：HTTPS 注册 PC UDP 端口，读取 Edge 的包号和 HMAC；为录制需自行实现重排、去重、重传、流控。  
**D. PC 主动拉取（推荐）**：Edge 维护当前录制的有界回放环与批次游标；PC 用现有 HTTPS 客户端长轮询 `GET /api/v1/mirror/tail?after_frame_seq=…`，拿到下一批/或空等待；把批次**持久化之后**才用新游标请求下一批（下一请求即 ACK）；环溢出用显式游标缺口表示。  
**E. 轮询 `/api/v1/history/samples`（不应作为候选实现）**：扫描 MCAP、全量解析、响应慢且阻塞 Edge 事件循环；只能做录后归档/查询，不是实时通道。

### 1.2 对比

| 维度 | A. WebSocket 推送 | B. SSE | C. UDP 分块 | D. PC 拉取（游标长轮询） | E. `/history/samples` 轮询 |
| --- | --- | --- | --- | --- | --- |
| 典型延迟（样本可用→PC 收齐） | 批间隔 + 发送；约 20–150 ms | 同 A，但文本编码/代理缓冲增加抖动 | 约 <20 ms（理想 LAN） | 批间隔 + 一次 LAN RTT；约 20–250 ms | 秒级～十几秒，随扫描量线性增长 |
| 传输可靠性 | TCP 有序可靠；断线可检测，补洞靠环/游标 | 同 A；代理/缓冲可能破坏实时性 | 无重传；丢包/乱序/重复常见，需自建可靠层 | TCP 有序可靠；断线、环溢出可显式识别 | HTTP 可靠但内容滞后且非“流” |
| 背压 | 需应用层 credit/窗口；否则 Edge 内存或 PC 积压 | 需服务端有界队列 + 阻塞写/断开 | 无背压；只能丢或阻塞发送 | **天然**：PC 不请求就不下发；Edge 环有界，满了丢最旧并记缺口；无需 per-client credit | 无实时背压概念；PC 只能控制轮询频率 |
| 重连补洞 | 重连 + cursor；需 per-client 状态/环 | 重连 + `Last-Event-ID`；ACK 另走 HTTP | 需自建序号/重传/去重/环 | 下一请求带 cursor；环覆盖即无缺口，否则显式缺口 | 只能重新查；无精确续传 |
| Edge 侧复杂度 | 高：长连接、ping/pong、发送任务、ACK 状态机、每客户端队列 | 中：事件流 + 独立 ACK 端点 + 缓冲/断开 | 高：UDP 可靠层等于重造 TCP | **低–中**：一个共享 ring + 两个只读 HTTP 路由；无 per-client 队列/连接状态 | 低但性能不可接受 |
| PC 侧复杂度 | 中：`websockets`/重连/ACK | 中：SSE 解析 + base64 + ACK | 高：ARQ/重组/流控 | **低**：现有 `httpx` 即可；同步循环/线程写入 | 低但数据不完整/慢 |
| 防火墙/端口 | 复用 Edge 443/8765 入站与 PC 出站，无新端口 | 同 A | 需 Edge→PC 入站 UDP；Windows 防火墙/AP 隔离风险 | 复用 Edge HTTPS 入站与 PC 出站，无新端口 | 同 D |
| 多客户端 | 需扇出/每客户端窗口 | 多订阅者需扇出 | 多接收者需地址表 | 共享 ring；每 PC 独立游标，无需每客户端发送缓冲 | 每次查询独立重算 |
| 语义匹配 | 适合“实时展示/控制” | 适合只读通知/文本 | 适合易失波形显示 | **适合录制**：PC 是唯一落盘方，节奏由落盘方控制 | 仅适合离线分析 |

### 1.3 推荐：PC 拉取式 HTTPS 游标长轮询（MVP）

选择 D，理由按重要性排序：

1. **录制不需要 WebSocket 的极限延迟。** 32ch×1kHz 的 20–100 ms 批次对“在线镜像”足够；V5 的 LAN 端到端验收目标是 P95 ≤ 1 s。批间隔已经决定了延迟下界，换 WebSocket 省下的只是毫秒级 RTT。
2. **背压和 ACK 变成同一件事。** PC 只有把上一批写入 MCAP、并把 durable 游标落盘后，才会发下一请求；`cursor` 即确认。Edge 不需要跟踪每客户端窗口、重传缓冲或发送任务；PC 慢/暂停时，环自然淘汰最旧批次，PC 恢复后得到明确缺口，而不是无限堆积。
3. **断线/重启就是一次新的 HTTP 请求。** 无长连接状态机、无 ping/pong、无半开连接判定；超时/错误状态清晰，重试沿用 `history_sync` 的退避思路。Edge 重启/换会话后会话 id 变化，PC 自然拒绝追加到旧会话。
4. **复用现有技术栈与安全边界。** HTTP 走现有 Edge TLS 入站；PC 直接用已有 `httpx`/`http.client`；`require_edit` 同款 Bearer/TLS 校验；不改 `/api/v1/events`，不新增 WebSocket 服务器配置，不需要新端口/新依赖。
5. **MVP 改动面小。** Edge：读 `Recorder.feed` 已入队样本 → 有界 ring；两个只读路由。PC：一个拉取循环 + MCAP 写入 + checkpoint。均可用 `unittest`/`TestClient`/mock HTTP 覆盖。

**代价与边界：** Edge 需要为当前录制持有有界 ring（阶段 1 默认 4 MiB、阶段 2 建议 16 MiB，见 §4、§5.3）；PC 离线/过慢超过环窗口会丢镜像尾部并记 GAP；**不保证**任何时刻的零延迟，也不保证 PC 镜像与 Edge 权威 MCAP 逐字节/逐样本一致（Edge 自己也可能因配额/磁盘丢弃）。如果未来出现“必须由 Edge 主动推送”的需求（例如亚 50 ms 多订阅者、跨 NAT 反向场景），可把同一批样本编码复用为 WebSocket 推送，并沿用同样的会话/游标/缺口语义；**MVP 不实现**。

### 1.4 为什么不复用现有三条通道

| 现有通道 | 为什么不能直接用于镜像 |
| --- | --- |
| `/api/v1/events` WebSocket（`app.py` `events()`） | 面向浏览器 UI 的**易失扇出**：只校验 Origin、无 Bearer 配对；`Client` 过载即 `overrun` 并关闭 1013；控制队列 32 / 数据 deque 8；广播所有 `unit.samples()` 而非 `recorder.demand`；没有录制会话/批次游标/断点重放/GAP 语义；样本帧还是面向显示的混合格式。把它改成录制通道会同时影响 UI 稳定性与权限模型。 |
| `remote.py` 的 `SCV1` UDP | 面向 Host **实时显示**：`SAMPLE=<16sIQd>` 32 B、`UDP_HEADER=<4sIIB>` 13 B + 16 B 截断 HMAC、每包最多 36 样本、1200 B 上限；TTL 6 s、2 s 续约；无 ACK/重传/重放/会话游标，`udp_gaps` 只是计数；Host 侧仅 8192 条易失 deque；依赖 Edge→PC 入站 UDP（部署文档要求防火墙放行）。把它用于录制必须重造可靠层，且会与显示争抢/互相影响。**可复用其字段语义（16 B key、seq、source_us、value），不复用其传输。** |
| `/api/v1/history/samples`（`History.query_samples()`） | 扫描 MCAP 的**查询/导出**接口：需要解析全部匹配会话/段/全部通道，`max_points`/时间窗不减少解析；PC 合成基准 32ch×1kHz×10 s 已需约 2.0–2.35 s、218–244 MiB，60 s 外推 12–14 s、1.3–1.45 GiB，且同步占用 Edge 事件循环。拿它轮询既得不到实时性，也会威胁正在进行的录制。 |
| `/api/v1/recordings/{filename}` + `history_sync.py` | **录后归档**：下载已关闭 MCAP（当前 Edge 下载每 64 KiB sleep 0.125 s ≈ 0.5 MiB/s，无 Range/摘要），或读取已索引历史。适合会话结束后的权威归档/补齐（见 §7），不能当实时样本流。 |

### 1.5 数据流与改动点（实施时）

```text
MCU ──agent-v2 GROUP_SAMPLE──▶ SerialTransport.received
                                  │
                    Workbench.collect() / Workbench.samples(unit)  [现有, 约 10 ms 轮询]
                                  │
       ┌──────────────────────────┼───────────────────────────────────┐
       ▼                          ▼                                   ▼
 EdgeStreams.publish          Recorder.feed()                   bench.clients
 (SCV1 UDP，显示用，易失)     │ 按 recorder.demand 过滤             (/api/v1/events，UI 用)
                              │ 成功 put_nowait 后                （均不改变）
                              ├──▶ Recorder.queue ──▶ 写线程 ──▶ Edge MCAP + History DB  ★权威
                              │
                              └──▶ [新增] MirrorHub.accept(session, generation, selected)
                                       │ 非阻塞；会话/代次/序号元数据
                                       ▼
                                  有界 MirrorRing（阶段 1: 4 MiB；阶段 2: 16 MiB / ≥10 s）
                                       │ 按批次游标保留/淘汰
                                       ▼
                         GET /api/v1/mirror/tail?after_frame_seq=…   ◀── PC MirrorClient
                         GET /api/v1/mirror/status                      （HTTPS+Bearer，只读）
                                       │
                                       ▼
                         PC MirrorWriter：按 Edge 同样 MCAP 子集写本地段
                         + manifest/checkpoint/gaps + 独立镜像会话目录
```

**Edge 侧（拟新增/最小改动）：**

- 新增 `MirrorHub`/`MirrorRing`（建议新模块 `gateway/smartcar_debug/mirror.py`；线格式采用 SCSF 原型，见 §2.2），由当前录制会话驱动；仅 `[mirror] enabled=true` 时挂接，关闭时无额外开销。
- `Recorder.feed()`：在 `queue.put_nowait()` **成功之后**，把同一 `(generation, selected)` 非阻塞交给镜像 sink；sink 满/异常只影响镜像（记镜像丢批），不得改变 `Recorder.feed` 返回、异常或 `dropped`/`gaps`。不修改写线程/权威 MCAP；不在 `Recorder.queue` 内混入镜像数据。
- `Workbench`：创建 hub，在 `collect()` 观察到录制开始/停止（现有 `record_state`/`recording` 状态变化处）时通知 hub 建环/结束会话/保留结束环；把 `History.get_session(recorder.session)` 的锚点只读暴露给 status/tail（若尚无锚点则 null）。
- `app.py`：新增 §5 的只读路由（仅 `mode=="edge"` 且启用时可用）；`settings.py` 增加 `[mirror]` 配置与校验。不改 `/latest`、`/workspace`、`/events`、`/recordings`、`/history/*`。
- **不修改** `history.py`、`recording.py` 写线程、`remote.py`、`serial_device.py`、MCU 协议、`workbench.record()` 控制逻辑。

**PC 侧（拟新增）：**

- 新模块 `gateway/smartcar_debug/mirror_client.py`（stdlib + 已有 `httpx` 可选；不 import FastAPI app）：会话发现/绑定、长轮询拉取、SCSF 解码、MCAP 写入、清单/缺口/checkpoint、重连退避。独立于 `history_sync`（不共用归档目录/跳过清单）；仅直连 Edge，不经 Host 代理（Host 目前也没有镜像代理）。
- 可选的薄 CLI/包装（实施时再定；不影响本文档范围）；**MVP 不接 Host 前端、Codex、MCP**。
- PC 侧使用 Edge-facing `device_id`（不是 Host 的 `edge-<digest>` 别名）；与 `history_sync` 相同陷阱，见 §5.5。

---

## 2. 协议：逻辑样本、SCSF 帧与 HTTP 游标绑定

协议分三层，**不要把三层混成一层**：

| 层 | 内容 | 归属/状态 |
| --- | --- | --- |
| L0 源语义 | MCU `GROUP_SAMPLE` 的 `(group, generation, sample seq, micros, scalars)`；Edge `Recorder.feed` 的 `(key, mcu_seq, source_us, value)` + 当前 `generation` | 现有 `protocol/agent-v2.txt`、`serial_device.py`、`recording.py`；**不改** |
| L1 帧/批编码 | `SCSF v1`（独立样本流原型 `gateway/smartcar_debug/sample_stream.py`）：`START/BATCH/GAP/HEARTBEAT/END`、分片、zlib、CRC32、`frame_seq`、通道流 `seq`、`mcu_seq`、`generation`、`var_key`、`source_us`、类型值 | **原型已存在、尚未接 app/Edge/MCAP**；本文按它的当前口径对齐，并列出适配要求（§2.2、§8） |
| L2 HTTP 游标绑定 | 新增只读 `GET /api/v1/mirror/status`、`GET /api/v1/mirror/tail`；HTTPS 长轮询、`after_frame_seq` 游标、回放环、204/410/409、权限 | **本文定义，当前未实现** |
| L3 PC 落盘 | PC 镜像 MCAP（Edge 同格式子集）、`manifest.json`、`checkpoint.json`、`gaps.jsonl`、独立会话目录 | **本文定义，当前未实现** |

### 2.1 每帧/每条样本的逻辑字段

需求中的“每帧 session / source_us / seq / var key / type / value”在 SCSF 中的落点如下。**`seq` 有两个，含义不同，必须分开**：

| 逻辑字段 | SCSF v1 字段（独立原型） | 类型 | 来源/语义（关键） |
| --- | --- | --- | --- |
| `recording_session_id` / session | 帧头 `session_id`（16 B raw；文本 32 位小写 hex） | 16 B | **Edge `Recorder.session`**（`uuid4().hex`）。一个 encoder/decoder、一个 PC 镜像会话只服务一个 session；不是 MCU `session`，也不是 Host key。 |
| `channel` | 样本 `channel` | u16，1–65535 | Edge 适配层为每个 `var_key` 分配的**镜像通道号**；同一 session 内稳定；`seq` 按它计数；不是 MCU 组号，也不是 MCAP channel id。 |
| `var_key` | 样本 `var_key` | **16 B raw = 32 hex** | 项目变量 key（128-bit，如 `fab1a91c76820e2b1c06b3b385013462`）。**不是 32-bit hex**；`remote.py` 的 `SAMPLE=<16sIQd>`、`workbench.py` 的 `bytes.fromhex(key)`、`/history/samples.var_key` 都是 16 B/32 hex。禁止截断或改写。 |
| `generation` | 样本 `generation` | u32 | 样本进入 `Recorder.feed` 时 Edge 的订阅代次（`Recorder.feed` 的 `generation` 参数）；串口重配会递增并清空组序号（`serial_device._configure_groups`）。**源元数据**，用于和 Edge 历史对账、识别跨代次重置；**不是镜像流缺口语义**。 |
| `mcu_seq` | 样本 `mcu_seq` | u32 | MCU `GROUP_SAMPLE` 的样本序号，即 Edge sample 元组 `sample[1]`、Edge MCAP 的 `seq`、`/history/samples.seq`。真实串口下同一组的变量共享同一个 `mcu_seq`（`serial_device._group_sample`）；Mock 是每变量独立。**Edge 适配层必须显式填真实源序**（原型默认填镜像 `seq` 只用于独立测试）。镜像流缺口判定不使用它。 |
| `seq` | 样本 `seq` | u32 | Edge 镜像编码器分配的**镜像流每通道序号**（0 起、按 2³² 回绕、跨 generation 连续）。**镜像流缺口检测/重连的唯一序号依据**（与 SCSF 原型一致）；它只数“镜像已接收并编码的样本”。不是 MCU 序号、不是 MCAP seq。 |
| `source_us` | 样本 `source_us` | u64 | MCU 单调微秒（Edge sample 元组 `sample[2]`）；PC MCAP 的 `log_time`/`publish_time = source_us*1000`；排序/去重/回放以它和 seq 为准，不用 PC 接收时间替代。 |
| `type` / `value` | 样本 `value_type`(u8)、`value_size`(u8)、payload | 枚举+原始字节 | `SampleType`：BOOL/I8/U8/I16/U16/I32/U32/I64/U64/F32/F64；F32/F64 原样 IEEE-754 位型（NaN 保留），整数按原宽度解码。PC 写 MCAP 时再决定 JSON 表示（§3.4）。 |
| `name/unit/file/line/encoding/size` | 不进入 SCSF 样本 | — | 从 **Edge 当前索引**（`GET /api/v1/indexes/{active_index}`）或 `mirror/status.channels[]` 取；用于 PC MCAP 的 channel 元数据/显示。索引不可得时 PC 仍可用 `var_key`+`value_type` 写可读 MCAP，但显示名降级为 key。 |
| `time_ms` / `time_estimated` | 不逐样本传；START 带 `source_anchor_us`/`epoch_anchor_ms` | u64 | 由 Edge 会话锚点换算：`epoch_anchor_ms + (source_us - source_anchor_us)//1000`。PC 系统时钟/时区只影响 PC 的接收记录；排序与回放不使用 `time_ms`。 |
| 帧序号 | 帧头 `frame_seq` | u64 | 每条帧（START/BATCH/GAP/HEARTBEAT/END）各自递增；只有 **BATCH 的 `frame_seq`** 是批次游标；游标不连续于所有帧。 |
| 批次源时间 | 帧头 `source_us` | u64 | SCSF 帧头/批次代表时间（供调度/缺口占位/对时诊断）；样本实际时间以样本自己的 `source_us` 为准。 |

> 结论：一条逻辑样本 = `(recording_session_id, channel, var_key[16B], generation, mcu_seq, seq, source_us, type, value)`；批次的 `frame_seq`、`START` 锚点、索引元数据补足会话/恢复/类型信息。这样同时满足“每帧带 session/source_us/seq/var key/type/value”，也保留与 Edge 历史对账所需的 `mcu_seq`+`generation`。

### 2.2 SCSF v1 帧/批编码（采用独立原型，当前未接产品）

`gateway/smartcar_debug/sample_stream.py`（只依赖标准库）已经给出可复用的编解码与缓冲原型；线格式 v1（全部小端）：

```text
magic "SCSF"(4) | ver=1(u8) | type(u8) | flags(u8) | reserved(u8)
frag_index(u16) | frag_count(u16) | session_id(16B)
source_us(u64) | frame_seq(u64) | body_len(u32)
body(body_len; 仅 BATCH 可 zlib)
crc32(u32, 覆盖 header+body；zlib.crc32)
```

- 帧头 48 B + CRC 4 B = **52 B 固定开销**；`START=1, BATCH=2, GAP=3, HEARTBEAT=4, END=5`；`flags.bit0` = BATCH body 经 zlib 压缩。
- 默认上限：单帧 16 KiB（其中 body 上限 16,332 B）；单批样本 ≤ 2048、未压缩 body ≤ 256 KiB；最多 64 分片；硬上限更高（由原型常量约束）。一个 BATCH 的全部片段连续、有序；可跨 HTTP 响应边界增量喂给 `StreamDecoder`。
- `Sample` 字段与 §2.1 一致：`channel, var_key(16B), value_type, value, source_us, seq(镜像流), generation, mcu_seq`。`mcu_seq` 在本原型可为 None（编码器填成 `seq`，只是方便独立测试）；**接入 Edge 必须显式填真实 MCU 源序 `sample[1]` 与 `generation`，否则不能用于和 Edge 历史对账**。
- `START` body = `source_anchor_us(u64), epoch_anchor_ms(u64)`；`TimeAnchor.to_epoch_ms()` 与现有 `history.py` 的 `time_ms` 公式完全一致。Edge 适配层应优先传入 History 会话行的锚点；原型在未显式传入时会用“首批 `source_us` + 编码墙钟”作 fallback 并照常发 START——**PC 必须把这类 fallback 标为 `time_estimated=true`，不得当成已登记锚点**；若没有可用锚点，则 `time_ms=null`，只用 `source_us`。
- `GAP` body = `channel(u16), reason(u8), reserved(u8), generation(u32), var_key(16B), from_seq(u32), count(u32)`；区间是**镜像流 `seq`**，不是 `mcu_seq`。原因码：`backpressure/expired/reconnect/encoder_dropped/upstream_gap`；另有解码器按镜像流 `seq` 跳变推断的隐式缺口 `missing`（不在线上）。**SCSF v1 不能表达游标（frame_seq）批次区间缺口**——那由 L2 HTTP 绑定负责（§2.3）。
- `END` body = 原因码（0 normal / 1 error），不带最后 cursor；最后成功持久化的 BATCH `frame_seq` 才是 cursor。`HEARTBEAT` 空 body，供推送式长连接保活；HTTP 长轮询用 204 表示“暂时没数据”，不强求 HEARTBEAT。
- `StreamDecoder`（PC 侧）支持任意分片/粘包、CRC、跨响应增量解析、重组、镜像流 `seq` 缺口占位、显式 GAP、重复/迟到样本剔除、会话切换、`ResumeState` 续接；`StreamEncoder`（Edge 侧）提供 `start/encode_batch/skip/gap/resume/heartbeat/end` 及一个**发送即出队**的有界队列（默认 64 批 / 1 MiB / 2 s，满了丢最旧并发 GAP）。
- **重要边界**：原型的队列不是可 ACK/重放的 ring：`drain()` 会移出批次，`resume(state)` 只重发 START 并按每通道流 `seq` 补 GAP，不重放真实 BATCH。本设计的 L2 回放环需要**另建有界 ring 保存已编码 BATCH 帧**（或扩展原型队列使其可按 `frame_seq` 重放）；不能把原型的 2 s 发送队列直接当本设计的 10 s 回放环。原型也不写 MCAP/SQLite、不做网络/鉴权/重试（见其文件头与 `docs/样本流协议原型.md`）。
- **采用前提**：若最终 `sample_stream.py` 的冻结接口与本表不一致，以本设计的字段要求为准并在合并前修正/扩展原型；不得上线两套并行的镜像样本线格式。

### 2.3 L2 HTTP 绑定：只读端点

只在 **Edge 角色**注册（Host 不注册 → 404）；实现已存在但 `[mirror] enabled=false` 时路由仍可探测但返回 403；`enabled=true` 时才挂 hub/tap/建环。所有请求：HTTPS + `Authorization: Bearer <token>`（本机回环的 smoke 例外见 §5.2）；不把 token 放 URL；禁止重定向与环境代理；响应类型与错误见下。**MVP 不新增 `/api/v1/stream`，也不新增 WebSocket/SSE/UDP。**

#### `GET /api/v1/mirror/status`

用途：PC/诊断/未来 UI 发现“当前是否可镜像、录的是哪个会话、环里有什么”；不改变任何状态。约 1 s 一次即可。

```jsonc
{
  "supported": true,
  "enabled": true,
  "authority": "mirror",                    // 只是标签：数据源 Edge 录制仍是权威
  "recording": {                             // 无录制且无结束环时为 null
    "active": true,
    "recording_session_id": "8ee2cdab65c64a09a01917cfb36354ee",  // = Recorder.session
    "device_id": "serial-…",                // Edge-facing id（不是 Host 的 edge-…）
    "device_name": "一号车",
    "build_id": "f475187b…",
    "index_digest": "43d6cb…",
    "active_index": "43d6cb…",
    "mcu_session_id": "13a859ce…",
    "boot_id": "…",
    "started_at_ms": 1766000000000,
    "origin": "manual",
    "source_anchor_us": 123456,             // 尚未登记时为 null
    "epoch_anchor_ms": 1766000000123,       // 尚未登记时为 null
    "time_estimated": false,                // 锚点是否缺失/推定
    "mirrorable": {"ok": true, "reason": "", "estimated_samples_per_second": 800},
    "channels": [                            // 仅 recorder.demand 的 keys；channel 由 Edge 编码器分配
      {"channel": 1, "var_key": "fab1a91c…", "name": "s_now", "type_name": "unsigned",
       "encoding": "unsigned", "size": 4, "unit": "", "file": "user/src/main.c", "line": 50}
    ],
    "ring": {
      "first_cursor": 1,                    // 本录制会话第一条 BATCH 的 frame_seq（START 占 0；以编码器实际为准）
      "oldest_cursor": 240,                 // 当前仍保留的最旧 BATCH frame_seq
      "latest_cursor": 812,                 // 已入环的最新 BATCH frame_seq
      "batches": 573, "bytes": 7340032,
      "seconds": 8.6,
      "ended": false, "end_reason": "", "ended_at_ms": null
    },
    "limits": {"batch_ms": 20, "max_batch_samples": 2048, "max_response_bytes": 262144,
               "wait_ms_max": 1000, "codecs": ["raw", "zlib"]}
  }
}
```

- `channels[]` 顺序稳定，`channel` 只在当前录制会话内有效；新录制/Edge 重启会重新分配。PC 以 `var_key` 为身份，不跨会话复用 channel 映射。
- `mirrorable.ok=false` 时给出原因（如 `rate_limit`：当前 `recorder.demand` 的估算样本率超过本档上限；见 §4.4）；**不通过降采样/改周期来“适配”**。
- 录制结束且环保留期内：`recording.active=false`、`ended=true`、`end_reason`、`ended_at_ms` 仍在；保留期（默认 30 s）后 `recording=null`。新录制开始会替换旧环（旧会话立即不可续）。
- `GET /api/v1/mirror/status` 不是 `/workspace` 的替代：它不嵌入 `recording`/快照；`workspace.recording`、`/latest` 不变。

#### `GET /api/v1/mirror/tail`（长轮询，一次取一段）

查询参数：

| 参数 | 类型/默认 | 说明 |
| --- | --- | --- |
| `recording_session_id` | 32 hex，必填 | PC 要绑定的 Edge 录制会话；与当前/保留的环不一致 → 409 `session_not_active`（旧会话被替换/已过期）或 404。 |
| `after_frame_seq` | u64，默认 `0` | PC 最后一次**成功持久化的完整 BATCH** 的 `frame_seq`；`0` 表示“从会话最早保留处开始”。下一请求带新游标即 ACK。 |
| `wait_ms` | int，0–`wait_ms_max`（默认 1000） | 长轮询等待上限：有新批/END 立即返回，否则最多等到超时返回 204。 |
| `max_bytes` | int，可选 | PC 建议的单次响应上限（软上限）；**一个完整 BATCH 不会因它被拆坏**；应从 status 的 `max_response_bytes` 起步，不小于服务端最大编码批。 |
| `accept_zlib` | 0/1，默认 0 | PC 是否接受压缩 BATCH；阶段 1 固定 0（只发 raw）；阶段 2 可为 1，由 Edge 决定是否压缩（flag 标在帧上）。 |

响应：

| 状态 | 体/语义 | PC 动作 |
| --- | --- | --- |
| 200 | `Content-Type: application/vnd.smartcar.mirror.scsf`（暂定名）；body 为**完整 SCSF 帧的有序拼接**：可选 `START`（首次/重连重发，锚点同会话不变）、零或多个完整 `BATCH`、可选 `GAP`、末尾 `END`（若已结束）。 | 增量喂 `StreamDecoder`；只对完整解码的 BATCH 落盘；游标推进到本响应最后一个完整 BATCH 的 `frame_seq`（持久化后）；若收到 END，先落完之前所有完整 BATCH 再收尾。 |
| 204 | 等待 `wait_ms` 内没有新的完整 BATCH/END（也没有需要立即给的 GAP）。无 body。 | 用同一游标立即重发长轮询；`wait_ms` 避免空转。 |
| 400/422 | 参数非法（session 格式、wait_ms 越界等）。 | 修参数；不重试同一错误。 |
| 401/403 | 未配对/未启用/不在允许列表/来源不允许。 | 停止并提示；**不重试风暴**；不影响 Edge 录制。 |
| 404 | 路由不存在（旧 Edge/未实现）或会话不保留。 | 旧 Edge → 显示“不支持镜像”；保留期已过 → 按会话丢失收尾（partial/interrupted）。 |
| 409 | `session_not_active`（新录制替换旧会话）、`cursor_ahead`（PC 游标超前于服务端）、`mirroring_not_ready`。 | `session_not_active`：结束旧镜像，按配置决定是否重新绑定新会话；`cursor_ahead`：停止并标记状态异常，**不得静默重置游标**。 |
| 410 | `cursor_expired`：JSON `{code, recording_session_id, requested_cursor, first_cursor, oldest_cursor, latest_cursor}`。 | 记录**外层游标缺口**（`layer="outer_cursor", source="cursor_expired", reason="ring_overflow"`，范围 `[requested_cursor, oldest_cursor)` 的游标/时间，样本级缺失由后续流 `seq`/`mcu_seq` 跳变确定）；用 `after_frame_seq = oldest_cursor - 1` 重发；若 `oldest_cursor` 缺失（无保留批）→ 409/404 收尾。**绝不把缺口当无数据。** |
| 429/503 | 客户端过多/Edge 忙；可带 `Retry-After`。 | 指数退避（上限如 30 s），不阻塞本地已落盘数据；Edge 录制继续。 |

**游标/ACK 的精确语义**（实现与测试按此写）：

1. **一个 `frame_seq` 唯一标识一条帧**；只有 `BATCH` 的 `frame_seq` 能作为有效 `after_frame_seq` 被 PC 持久化并回传。`START/GAP/HEARTBEAT/END` 也占 `frame_seq`，所以**游标数值不连续是正常的**。PC 的初始游标为 0（尚未持久化任何批）；SCSF 的 START 先占用 0，首个 BATCH 的 `frame_seq` 从 1 起（若实现调整编码器，仍须保证任何 BATCH 的游标 > 0，且 0 保留给“从最早开始”）。
2. 服务端返回“保留环中 `frame_seq > after_frame_seq` 的帧（按线序）”；不能返回已被确认（≤ cursor）的 BATCH；若 `after_frame_seq` 等于当前最新 BATCH → 等待新批/END（204 或后续 200）。
3. `after_frame_seq=0` 且 `first_cursor == oldest_cursor` → 从会话第一保留批开始；若 `oldest_cursor > first_cursor` → 410（会话开头已淘汰），PC 记缺口后用 `oldest_cursor - 1` 重取最旧保留批。
4. `after_frame_seq > latest_cursor` → 409 `cursor_ahead`（PC 状态损坏/错会话）。`after_frame_seq` 落在 `[oldest_cursor-1, latest_cursor]` 且不为 0 时按“取大于它的帧”处理（允许 `oldest_cursor-1` 这个非 BATCH 值作为“从最旧开始”的锚点）。
5. 一次响应可含多个完整 BATCH（受 `max_bytes` 与服务端批量上限约束）；**游标只推进到最后一个完整解码并持久化的 BATCH**，未完整到达/校验失败的批不推进。
6. **ACK = 下一次请求的 `after_frame_seq`**；没有单独 ACK 端点。Edge 的环按 `ring_bytes`/`ring_seconds` 淘汰，不按 ACK 释放（单写者/多读共享环）；PC 的 durable cursor 可能落后于 fetch，重启后从 durable cursor 重取。
7. 同一会话多 PC：各自独立 `after_frame_seq`；环共享；一个慢客户端不会改变环规则，各客户端各自收到 410/缺口。

#### 建议的服务端处理流程（伪代码）

```text
on tail(session, after_frame_seq, wait_ms, max_bytes, accept_zlib):
  if not mirror_enabled or not allowed(caller): 403
  ring = mirror.ring_for(session)                     # 仅当前/保留的结束会话
  if ring is None: 409 session_not_active / 404
  if after_frame_seq > ring.latest_cursor: 409 cursor_ahead
  if after_frame_seq == 0 and ring.oldest_cursor > ring.first_cursor: 410 cursor_expired
  if after_frame_seq != 0 and after_frame_seq < ring.oldest_cursor - 1: 410 cursor_expired
  await condition until (ring has BATCH with frame_seq > after) or ring.ended or deadline
  frames = [START if first/reconnect] + ring.frames_after(after, max_bytes, accept_zlib)
           + [GAP... if evicted ranges known] + [END if ring.ended and nothing left]
  if no frames and not ended: 204
  return 200, frames                      # 只读；不修改 recorder/环以外的任何状态
```

> 说明：`GAP` 的显式原因码仅用于镜像流 `seq` 的缺口；环淘汰时若 Edge 能按被淘汰批的通道/流 seq 生成 `GAP(expired)` 更好；若未生成，PC 由 `StreamDecoder` 的 `seq` 跳变得到隐式缺口（`reason="missing"`），并在 manifest 中同时记外层游标缺口。**不伪造样本。**

### 2.4 批量、压缩、分片、限值

- **批量**：Edge 每 `batch_ms` 或达到 SCSF 上限（样本数/未压缩字节）先到者封一批；每批是一个 SCSF BATCH（可分片），批内按样本顺序。阶段 1 可设 `batch_ms=100`（8ch×100Hz → 每批约 80 样本）；阶段 2 建议 `batch_ms=20`（32ch×1kHz → 每批约 640 样本，低于 2048/256 KiB 上限；或 50 ms 时约 1600 样本）。**`batch_ms` 只影响延迟/批次大小，不改变采样率或样本集合**。
- **压缩**：`FLAG_COMPRESSED` 只作用于 BATCH body（zlib）；`START/GAP/END` 不压缩。阶段 1 `accept_zlib=0`、不压缩；阶段 2 在 PC 声明接受且“压缩后显著更小 + Edge CPU 有余量”时才启用。建议压缩等级从 1（或原型的 6 经实测）比较；收益目标 ≥20% 字节减少且 Edge 增量 CPU 在预算内，否则默认关。TLS 已提供传输加密/完整性；应用层 zlib 只为带宽，不作为安全边界。解压后大小受原型上限约束，防压缩炸弹。
- **分片**：SCSF 单帧默认 ≤16 KiB，单个 BATCH 最多 64 片；分片属于同一 BATCH、连续有序；PC 的 `StreamDecoder` 可跨 HTTP 响应重组。**一个完整 BATCH 不跨两个长轮询响应拆开**（若一批编码后超过 `max_bytes`，服务器仍整批发或 PC 提高 `max_bytes`；PC 默认 `max_bytes` 不小于 status 的 `max_response_bytes`）。未收齐分片的 BATCH 不计入游标/不落盘；后续帧到达时由解码器判 `FragmentLost`，PC 记缺口。
- **完整性**：每帧 CRC32 校验；CRC 失败只丢该帧并计数（可能连带丢一个批的完整性）；PC 不把 CRC 失败的批写入，记 `bad_frame`/缺口。CRC 不是密码学认证；传输安全由 TLS + 配对 Bearer 提供。
- **背压/内存上界**：见 §4.4；Edge 侧无 per-client 队列，只有共享 ring；`max_clients` 限制并发长轮询（超出 429）；`max_response_bytes` 限制响应；`wait_ms_max` 限制挂起时间；PC 一次只发一个 tail 请求。

### 2.5 重连/补洞流程（客户端）

```text
1. PC 启动/重连：GET status（带 Bearer）→ 选 recording.session_id（可配置 auto_follow）
2. 读本地 checkpoint（若有）：recording_session_id、durable_cursor、resume_state（每 channel 期望流 seq）、
   MCU 对账基线（每 (var_key,generation) 的 mcu_seq）、文件/游标
3. 若本地会话 id ≠ Edge 当前会话：结束旧镜像（partial/interrupted），新建 mirror_session；
   不得把新录制的样本追加到旧 MCAP/旧游标。
4. 以 after_frame_seq=durable_cursor 发 tail；若 410：记录外层缺口，按 oldest_cursor-1 重取；
   若 409 cursor_ahead：停止并报状态异常；若 403/404：停止/提示；网络错误：指数退避重试同一游标。
5. 200：增量解码；完整 BATCH → 写入 MCAP（或暂存至可写）→ 更新 checkpoint/durable_cursor →
   下一请求带新 durable_cursor。204：立即（或略退避）重发同一游标。
6. 收到 END：处理完之前完整 BATCH、写 END 元数据/结束段、manifest=complete|partial、关闭。
7. 全程：不使用 /history/samples；不调用 record_start/stop；不重配 Edge；不写 Edge。
```

**重连补洞的语义**：在 Edge 回放环仍覆盖时，从 durable cursor 重放 → 不产生镜像缺口（PC 已持久化的批次不会重取；重取的重叠批用游标+身份去重）。环已淘汰 → 410 外层缺口 + 后续 `seq`/`mcu_seq` 缺口；PC 明确标 partial。**补齐**（用 Edge 权威历史回填）是阶段 2 的可选能力，见 §3.5、§6.3；不是“重连即自动无损”。

### 2.6 与 agent-v2 / SCV1 UDP 的复用边界

| 项 | agent-v2（`protocol/agent-v2.txt`、`serial_device.py`） | SCV1 UDP（`remote.py`） | 本设计 SCSF/HTTP 镜像 |
| --- | --- | --- | --- |
| 链路 | MCU ↔ Edge 串口/USB（COBS、帧头 `<BBHH>`） | Edge → Host 实时显示（UDP，`SCV1`，HMAC） | Edge ↔ PC（HTTPS 长轮询，Bearer/TLS） |
| 序号 | `GROUP_SAMPLE`：group+generation+组 seq+source_us | 包号/代次；样本 16B key+seq+micros+value | 镜像流 per-channel `seq` + 源 `mcu_seq`/`generation`；批次 `frame_seq`（游标） |
| 可靠性 | 串口 v2 自身语义 | 无 ACK/重传/重放；UDP 可能丢/乱序 | TCP/TLS + 游标续传 + 有界环 + 显式缺口 |
| 用途 | 设备采样 | 显示/易失波形 | 录制副本（非权威） |
| 复用 | 只复用语义：`mcu_seq`=组 seq、`source_us`、`generation`、16B key、value 类型；**不改协议、不加命令、不改固件** | 只复用字段思想/16B key/u64 微秒/f64；**不复用 UDP 传输、注册/续约、显示扇出** | 新增 SCSF magic `SCSF`/独立版本；不与 `SCV1`、agent-v2 混用 |

一句话：**源语义沿用 v2/现有样本元组，线格式是新的独立 SCSF；传输不走 SCV1 UDP、不走 `/api/v1/events`。**

---

## 3. 一致性：权威、缺口、时间、去重与恢复

### 3.1 权威关系与镜像采集点

- **唯一权威 = Edge 本地录制。** `Recorder` 的 MCAP、`History` 的 session/segment/event/gap、`/history/*` 查询和 `recording.state()` 是官方事实；PC 镜像目录只是**派生副本**，`authority:"mirror"`。镜像不能改变 Edge 的任何状态，也不能被任何官方接口当成 Edge 历史返回。
- **采集点**：`Recorder.feed()` 在 `demand` 过滤后、`queue.put_nowait()` **成功**之后，把 `(generation, selected)` 交给 `MirrorHub`。因此：
  - 只有 `recorder.demand` 的变量会进镜像；不镜像 `unit.samples()` 里的其他 consumer 样本（watch/plot/temporary/mcp/vofa 额外需求都不拉全量）；
  - `Recorder.queue` 满时该批被 Edge 丢弃，镜像也收不到这批（符合“镜像不超越 Edge 的已接收路径”）；Edge 的 `queue_full` gap 仍在 Edge 历史里；
  - 已被 Edge 接收、但随后因配额/磁盘/写错误被 Edge 丢弃的样本，**可能仍留在镜像里**（镜像只看到入队）。这是副本差异，不是镜像更权威：Edge 历史仍有权威的 `quota_exhausted`/`disk_low` 等 gap/停止原因；PC 不得用镜像覆盖或“修正” Edge 历史，UI 必须标明“以车端为准”；
  - 镜像调用永不反向进入 `Recorder.feed`；sink 满/抛错只影响镜像侧，`Recorder.feed` 的返回、`dropped`、`gaps` 与写线程行为必须逐项相同（§6.4 测试）。
- **只镜像样本。** 阶段 1/2 不镜像 LOG/调参事件/图像/LOG 订阅；这些仍只在 Edge 权威历史中（需要时用 `history_sync`/`/history/events` 查询）。镜像 MCAP 的元数据可注明 `events_not_mirrored=true`；PC 不得让用户误以为“镜像里有完整事件”。
- **不改变控制事件**：不因为镜像存在而记录“事件”到 Edge；不把镜像的丢批写进 Edge `history_events`；不改变 `recorder.state()`/`workspace.recording`。
- **别名陷阱**：PC 镜像直连 Edge，`device_id` 必须是 Edge-facing（`serial-<hex>`/`<edge>-mcu` 等 Edge `recorder.device`），不能是 Host 本地的 `edge-<digest>`；后者在 Edge 上只会得到空结果/409（与 `history_sync` 的映射陷阱一致）。镜像目录用 Edge-facing id 或本地别名均可，但文件内必须记录 Edge 的真实 id 与会话 id。

### 3.2 镜像缺口语义（两层序号，分别记账）

**定义：**

- **镜像流层**（`layer="mirror_stream"`）：`channel` + 镜像流 `seq`。`seq` 是 SCSF 编码器按通道从 0 起、每镜像一条样本 +1（u32 回绕、跨 generation 连续）的序号。**只有这一层用来判断“PC 副本丢了样本”**：期望 `(prev+1) & 0xFFFFFFFF`；`delta=(cur-prev)&0xFFFFFFFF`：`delta==0` 或 `delta>=0x80000000` 视为重复/迟到（丢弃，不计缺口；解码器也会处理）；`1<delta<0x80000000` 时缺 `delta-1` 条。来源：SCSF 显式 `GAP`（`backpressure/expired/reconnect/encoder_dropped/upstream_gap`）或解码器由流 `seq` 跳变推断的 `missing`。**这是镜像副本的缺口，不代表 Edge 录制缺失。**
- **源层**（`layer="edge_source"`）：`(var_key, generation)` + `mcu_seq`。`mcu_seq` 是 MCU 组样本序号/Edge MCAP `seq`。首次见到一个 `(var_key,generation)` 为基线；同代次内 `mcu_seq` 跳变 `delta>1` 时，缺 `delta-1` 个源样本，记 `reason="mcu_seq_gap"`（推断）；`generation` 变化 → **重置基线，不报缺口**（重配/换组导致 MCU 重新编号）；`delta==0`/`>=0x80000000` 视为重复/迟到/源复位警告（`source_seq_reset` 事件，不伪造缺口）。Edge 自己因 `queue_full` 丢弃的样本会表现为镜像流 `seq` 连续但 `mcu_seq` 跳变 → 应记为**源层缺口**（Edge 历史也有对应 gap）。它是对 Edge 历史的对账线索，不替代 Edge 官方 gap 统计。
- **外层游标层**（`layer="outer_cursor"`）：HTTP 410/环淘汰造成的 `frame_seq` 批次区间缺口。它记录“哪些批次不可重放”，样本级缺失再由随后数据的两层序号跳变落实；同一段缺失可能同时有 outer 与 stream/source 记录，manifest 应分别计数并标 `related`，**不要把它们相加成“独立缺失样本数”**。

**不是缺口的情况：**

- 会话/通道首次样本（基线）；某变量在当前批没有样本（不同周期/未到采样时刻）；`source_us` 的时间跳变（调度抖动/暂停，不代表丢样）；流 `seq`/`mcu_seq` 回绕（按模数公式）；重连/重放造成的重复（去重）；generation 变化（按新基线）；变量按自身周期抽样（不同变量的 seq 不互相比较）。
- 特别地：**真实串口下同一组的变量共享同一个 `mcu_seq`**，因此不能拿 A 的 `mcu_seq` 去补 B，也不能把组内一个变量缺失当成其他变量缺失；按 `(var_key, generation)` 各自跟踪。Mock 设备每变量独立序号，也按各自跟踪。
- **late attach**：若 PC 在录制中途才开始，`after_frame_seq=0` 会因环已淘汰开头而收到 410；PC 记 `outer_cursor` 缺口（reason `late_attach`/`ring_overflow`），再取最旧保留批。若 PC 显式选择只镜像“从现在开始”，manifest 记 `start_mode="live"` 与 `first_kept_cursor`，不把未镜像的会话开头算作传输丢失（UI 显示“未镜像开头”）。MVP 默认从最早保留处开始，不提供“无提示地从最新开始”。

**公式与范围：** 闭区间 `[from, to]`；`missing = (to - from + 1) & 0xFFFFFFFF`；`to = (from + missing - 1) & 0xFFFFFFFF`。跨 2³² 回绕时 `from > to` 是合法表示。`delta>=0x80000000` 不按大缺口处理（与现有串口/解码器“半区”规则一致），避免把乱序/旧包误报成巨大缺口。

**已知现状（不在本设计修改范围）：** 现有 Edge `History._inferred_gaps()` 对每条 `(session, var_key)` 序列按 `seq` 比较，**没有按 `generation` 分段**；录制中改配置/临时 watch 使 generation 递增并重置组序号后，Edge 历史查询可能把代次切换误报成 `sequence_gap`。PC 源层缺口跟踪按 `(var_key, generation)` 重置，不复制这个误报；是否修 Edge 历史的推断逻辑是另一个改动（本文不改 `history.py`）。复核时应保留这一差异说明，避免把 PC 源层缺口数与 Edge 推断缺口数直接对比。

### 3.3 时间锚点

- **样本时间只用 `source_us`**（MCU 单调微秒）；`time_ms` 是估算墙钟，不是跨端同步时钟。
- Edge 权威锚点来自 `History` 会话行：`source_anchor_us` = 首个登记分段的起始 `started_us`；`epoch_anchor_ms` = 该段开始时的 Edge 墙钟 ms（`register_segment()` 中 `source_anchor_us` 只写一次、`epoch_anchor_ms` 用 `COALESCE`）；`time_ms = epoch_anchor_ms + (source_us - source_anchor_us)//1000`（整除向下取整）。`time_estimated=false` 仅在会话已登记且两锚点都存在时成立；否则按 `History._session_anchor()` 的推定规则为 `true`。
- **镜像必须优先使用 Edge 同一会话的锚点**。`/api/v1/mirror/status` 返回 `source_anchor_us`/`epoch_anchor_ms`/`time_estimated`；SCSF `START` 携带同一对（`source_anchor_us`、`epoch_anchor_ms`）。PC manifest 记录 `anchor_source:"edge_history"`（可用）或 `"scsf_fallback"`（锚点尚未登记时原型用首批 `source_us` + 编码墙钟的 fallback）或 `"none"`。**仅使用 Edge 锚点时才可与 `/history/samples.time_ms` 对齐并标 `time_estimated=false`；fallback 必须标 `time_estimated=true`，不得冒充已登记锚点。**
- 实现注意：Edge 历史锚点在写线程首次 `register_segment()` 时生成，可能比 `Recorder.feed` 晚几毫秒。适配层应在取得锚点后再固定 SCSF anchor（可在有界缓冲内等一小段；超时/History 不可用则用 fallback 并标 `time_estimated=true`）；同一会话的 START 锚点不得在重连时改变（SCSF `start()` 也要求重发同值）。PC 若收到同一会话锚点变化，按协议错误/会话重建处理，不静默改时间基准。
- **PC 本地时钟**只用于 `received_at_ms`、manifest 时间、日志；PC 校时/时区变化不影响 `source_us`、游标、排序或去重。`time_ms` 仅用于显示/跨会话浏览；按时间筛选离线数据时以 `source_us` + 会话锚点为准。
- MCU 复位/新 boot 会换 Edge 录制会话（设备离线→录制停止→新会话）和 `mcu_session_id`/`boot_id`；不同 boot 的 `source_us` 不可比较；不得把两个会话的 `source_us` 直接拼接成一个时间轴。

### 3.4 PC 落盘：MCAP、清单、缺口、checkpoint

**目录布局（独立于 `history_sync` 归档目录）：**

```text
<mirror_root>/<edge_device_id>/<edge_recording_session_id>/mirror-<mirror_session_id>/
  session.json          # 握手快照：Edge 会话/build/index/mcu_session/boot/锚点/channels/选择/协议版本
  manifest.json         # 当前状态、游标、计数、段列表、缺口摘要（原子替换）
  checkpoint.json       # durable cursor + 当前段/偏移 + resume_state + 源层基线（原子替换）
  gaps.jsonl            # 逐条缺口（append-only/原子快照均可；带 schema/来源/区间）
  recordings/
    <mirror_session_id>-0000.mcap.incomplete   # 写入中；正常关闭后 rename 为 .mcap
    <mirror_session_id>-0001.mcap
  events.jsonl?         # 阶段 1/2 不写（事件不镜像）
```

- `<mirror_session_id>` 是 PC 自己生成的 32 位 hex（`uuid4().hex`）；与 Edge `recording_session_id` 不同；`session.json`/`manifest.json` 记录两者关联。文件名沿用 Edge 的 `<session>-NNNN.mcap[.incomplete]` 形状，使 `history.read_mcap()` 可直接读取；不要把镜像文件写进 Edge 归档的 `sessions/<edge_session>/recordings/`。
- **MCAP 兼容**：优先复用 Edge `Segment` 的格式子集（schema/channel/sample 记录、`smartcar-source`/`smartcar-end` 元数据、`.mcap.incomplete`→`.mcap` 原子改名）。PC 写入器（建议新 `MirrorWriter`，不直接用 `Recorder`）写：
  - header（空 profile / library `smartcar-debug` 或 `smartcar-debug-mirror`）、schema `smartcar.scalar`；
  - 每个 `var_key` 一个 channel（`channel_id` 本地 1..n，独立于 SCSF channel；元数据来自 Edge 索引/status.channels，`key/file/type/unit/line/size/encoding/name`；索引缺失时降级用 key + value_type）；
  - 样本记录：`seq = mcu_seq`（与 Edge 历史一致）、`log_time=publish_time=source_us*1000`、payload `{"value": <value>, "generation": <generation>}`；必要时可在 payload 加 `"mirror_seq"` 而不影响现有 `read_mcap`（它只取 value/generation；建议 MVP 不加，节省空间）；
  - `smartcar-source` 元数据：`device`（Edge-facing）、`session_id`（MCU session）、`build_id`、`index`、`epoch`、`recording_session_id`（**Edge 录制会话 id**，`read_mcap()` 用它回填关联）、`mirror_session_id`、`started_at_ms`、`source_anchor_us`、`epoch_anchor_ms`、`time_estimated`、`origin`、`ordinal`、`mirror=true`；`smartcar-end` 包含 `mirror_status`、`cursor`、`gaps`、`samples`、`reason`、`ended_at_ms`。
  - **值语义**：SCSF 保持原始类型/位型；PC 写 MCAP 时按 `value_type` 转成 JSON 数字/布尔；整数按原值（≤2⁵³ 内精确，本协议标量最高 64 位——若进 MCAP/JSON 的 i64/u64 超过 2⁵³，JSON 数字会丢精度；阶段 1/2 的 E18 标量是 1/2/4 字节，无此问题；若未来有 64 位标量，PC 应保留原始字节/十进制字符串并在 manifest 标注，不得静默丢精度）。F32/F64 非有限值（NaN/±Inf）在 MCAP JSON 中用 `null` 表示（与现有 `read_mcap`/`None` 语义匹配），原始位型可在 sidecar/备注保留；PC 不得把 NaN 当 0。
- **不写 Edge `History` SQLite**；PC 侧阶段 1/2 不建 SQLite 索引；MCAP + sidecar 即可用 `read_mcap` 读；PC 端按会话/变量查询可作为后续独立模块（不在本设计 MVP）。
- **缺口文件**：`gaps.jsonl` 每条含 `schema:"smartcar-mirror-gap/1"`、`mirror_session_id`、`recording_session_id`、`layer`（`mirror_stream`/`edge_source`/`outer_cursor`）、`source`（`gap_frame`/`inferred_stream`/`inferred_source`/`cursor_expired`/`heal`/`late_attach`）、`reason`、`channel`/`var_key`/`generation`、`from_seq`/`to_seq`/`missing`、`from_mcu_seq`/`to_mcu_seq`、`from_cursor`/`to_cursor`、`from_us`/`to_us`、`detected_at_ms`、`healed`。缺失字段按层省略。`manifest.summary` 分别统计 `mirror_stream_gaps`、`edge_source_gaps`、`outer_gaps`、`missing_mirror_samples`、`missing_source_samples`（不可相加成总缺失）；`gaps.jsonl` 超过上限（如 10,000 条）时保留摘要并标记 `gaps_truncated`（不静默丢统计）。
- **状态**：`mirroring`（运行中）；`complete`（正常 END、无未 heal 的 mirror/outer 缺口、且已处理到最后 BATCH；注意仍不等于 Edge 权威校验通过）；`partial`（正常结束但有镜像缺口，或 Edge 源层缺口已记录）；`interrupted`（PC/Edge 非正常中断，未收到 END）；`failed`/`corrupt`（完整性冲突/写失败）。`manifest` 还须写 `edge_recording_session_id`、`edge_session_status`（若可查，阶段 2）、`authority:"mirror"`、`not_authoritative:true`。

**Checkpoint / 崩溃恢复（必须按此实现，否则“重连补洞”会变成“重复或静默丢”）：**

1. PC 写入器把一批的 MCAP 记录写入；**先 `flush()`，再按 `checkpoint_interval_ms`（默认 1000 ms）`os.fsync()` 数据文件**；只有数据已 fsync，才原子写 `checkpoint.json` 并推进 `durable_cursor`（= 该批的 BATCH `frame_seq`）。`fetch_cursor`（已收到/已写但可能尚未 fsync）不得作为重连起点。
2. `checkpoint.json` 至少含 `{recording_session_id, mirror_session_id, durable_cursor, fetch_cursor, segment_name, segment_bytes, samples, resume_state(channel→next stream seq), source_baselines(var_key,generation→last mcu_seq), gaps_count, saved_at_ms}`；同目录临时文件 → flush → fsync → `os.replace`。
3. 进程崩溃/断电后：已有 `.mcap.incomplete` 保留为残留证据，**不向既存文件尾部追加**（可能截断/损坏）；从 `checkpoint` 的 durable cursor 重新向 Edge 拉取，写入**新段**（`ordinal+1`），旧段保留为 `incomplete`。若 checkpoint 缺失/损坏：不猜游标，保留旧文件，新建 mirror session 并在 manifest 记 `recovery="no_checkpoint"` + 外层缺口。
4. durable cursor 可能落后 0–~1 s；重新拉取会产生重叠样本。PC 必须按身份去重：`(var_key, generation, mcu_seq, source_us)`（并参考流 `seq`）；重复直接跳过，**不得写重复 MCAP 记录**；同身份但值/时间冲突 → `integrity_conflict`，停止写入并标 corrupt，绝不覆盖。
5. 若重启时 Edge 环仍覆盖 durable cursor → 无损续传；若已被淘汰 → 按 §2.5 410 流程记 `outer_cursor` 缺口；若 Edge 已经结束录制 → 结束环仍保留 30 s 时尽量收尾，否则 `interrupted/partial`。PC 不得向 Edge 发送任何“回滚/恢复”命令。
6. MCAP 段正常关闭时才写入 footer/end 并 fsync/rename；段轮转默认 60 s/128 MiB（可按 PC 盘调整；与 Edge 默认类似）。PC 崩溃时只损失当前未 fsync 的尾部（≤ checkpoint 间隔 + 段尾），不丢已 durable 数据。

### 3.5 去重、恢复与“补齐”

- **批级去重**：`frame_seq <= durable_cursor` 的批不再请求；请求间隔重叠（换班/恢复）时客户端忽略已处理批；解码器按流 `seq` 剔除重复/迟到样本（原型 `SampleBatch` 语义）。
- **样本级去重键**：`(var_key, generation, mcu_seq, source_us)`。`stream seq` 也用于解码器去重/缺口；两者不混用。跨 generation 的相同 `mcu_seq` 不视为同一身份；跨会话/跨 boot 永不合并。
- **不覆盖**：同身份不同值/时间戳 → 完整性冲突；停止镜像并保留证据，不以新覆盖旧。
- **乱序**：HTTP 有序；解码器假设帧按序到达（SCSF v1 不支持 UDP 乱序）。若出现批内/批间乱序（不应有），PC 以解码器期望流 `seq` 为序；`mcu_seq` 旧值/半区视为迟到丢弃并计 `out_of_order`，不报缺口。
- **补齐（阶段 2 可选，不是 MVP）**：Edge 会话结束、权威 MCAP 完整后，PC 可用现有 `history_sync`/`/history/samples` 或下载权威 MCAP，按身份找出镜像缺失的区间并写入 **heal 段/新镜像会话**（附 `provenance:"edge_history_backfill"`），再标 `healed=true`。约束：只补 Edge 权威文件确认存在的样本；不修改/覆盖已完成的镜像 MCAP（另写新段，读取时按身份合并）；不改 Edge；补齐只在会话结束后做（录制中重查询会阻塞 Edge 事件循环，且下载限速约 0.5 MiB/s）；`history_sync` 归档目录仍保持独立，不把镜像目录当官方归档。**当前未实现。**

### 3.6 停止控制权

| 动作 | 谁可以/怎样做 | 对 Edge 录制的影响 | 对镜像的影响 |
| --- | --- | --- | --- |
| 开始 Edge 录制 | 既有 `POST /api/v1/workspace` `action=record_start`（仅 Edge；Host 对远端代理；权限/冲突逻辑不变） | 开始权威会话；`recorder.session` 新 32-hex | 若镜像启用且 PC 配置绑定/自动跟随，可开始拉取；**镜像不存在不会触发录制**，开启镜像也不会自动开始录制。 |
| 停止 Edge 录制 | 既有 `record_stop`（用户/配额/磁盘/设备断开/索引变更/关闭） | 停止权威录制、写 end、记录 reason | hub 收尾/环保留 30 s；PC 读到 END 后 drain 并 close；不能在镜像接口里触发此动作。 |
| 开始/停止 PC 镜像 | PC 本地 `MirrorClient.start()/stop()`（未来 CLI/UI；本任务不实现） | **无影响**；不调用 `configure()`、不新增 demand，因此停止镜像不会释放/改变任何采样需求 | 本地停止拉取并正常关闭/标记；若 PC 崩溃，Edge 仅按环/保留期自然释放，无会话租约。 |
| 修改 Edge 方案/订阅/周期 | 既有 workspace 操作 | 录制继续；`generation` 可能递增、组序号重置 | 镜像继续同一录制会话（`generation` 变更是源元数据；流 `seq` 跨代次连续）；PC 重置源层基线，不误报缺口；镜像不参与该变更。 |
| 镜像 token 被撤销/不在允许列表 | Edge 配置/配对变化 | 无影响 | 下一次 tail 401/403；PC 停止并提示；不重试风暴。 |

**要点：** 镜像没有“停止 Edge 录制”的权限或能力；反过来 Edge 用户停止录制会终止镜像（先 END 后关）。镜像不会延长或阻止任何 Edge 停止条件（配额/磁盘/设备断开/索引变更）。PC 的“停止镜像”与“停止车端录制”在 UI 上必须分开（§7.3）。

### 3.7 故障/边界行为矩阵

| 事件 | Edge 本地录制（权威） | 镜像流/PC | PC 镜像文件与状态 |
| --- | --- | --- | --- |
| PC 暂停拉取 ≤ 环窗口（10 s） | 继续，无影响 | 环继续追加；PC 恢复后用 durable cursor 重放；无缺口 | 正常续写；游标推进 |
| PC 暂停 > 环窗口 | 继续，无影响 | 恢复请求 410；PC 先记 `outer_cursor` 缺口，再取最旧保留批；后续流/源缺口按跳变记录 | `partial`；不伪造缺失区间 |
| PC 断网/进程被杀/断电 | 继续，无影响 | 无 ACK/租约；环继续并入、淘汰；无 per-client 资源需清理 | 重启后从 checkpoint 继续；旧 `.incomplete` 保留；在环内则无缝续，否则缺口/中断；不重复/不覆盖 |
| PC 磁盘慢/满/低于最小剩余 | 继续，无影响 | PC 停止发下一请求（背压）；环自然淘汰；不向 Edge 发停止 | 镜像停止/`partial`，记录 `pc_disk_full`；Edge 继续；不得删 Edge 历史或自动覆盖旧文件 |
| Edge 用户 `record_stop` | 正常收尾，写 end/索引（`用户停止`） | hub END + 环保留 30 s；PC drain、close | 无缺口且有 END → `complete`（仅表示镜像副本收齐）；有缺口 → `partial` |
| Edge 配额/磁盘/写失败停止 | 正常/异常收尾，权威 gap/停止原因入 Edge 历史；`.incomplete` 可能残留 | hub 收到停止原因 → END；镜像可能含 Edge 已接收但未写入的少量样本 | `partial`/`interrupted`；manifest 记 `edge_stop_reason`；**以 Edge 为准**，PC 不覆盖/不“修复” Edge |
| Edge 设备断开 / MCU 复位 | `recorder.stop("设备断开")`；会话/索引可能变化 | END；旧会话关闭；新录制是新 `recording_session_id` | 旧镜像收尾；不得把新会话样本追加到旧 MCAP/旧游标；可另行绑定新会话 |
| Edge 进程崩溃/断电 | 权威 MCAP 停在最后一个段（`.mcap.incomplete` 可读前缀）；无 END | PC 请求失败/超时；无 END；重启后旧会话不保留（新会话新 id） | 旧镜像 `interrupted`；不自动跨会话续；PC 可保留自己已拉到的样本（可能比 Edge 已 fsync 的新），但仍非权威 |
| Edge 进程重启（同会话不保留） | 新 `recorder.session` | 旧 tail 409/404；PC 结束旧绑定；按配置决定是否绑定新录制 | 新目录/新 mirror session；不混合 |
| MCU 重配/切换 generation（录制中改配置/临时 watch） | 继续录制；generation 变、组序号重置 | 流 `seq` 跨代连续；`mcu_seq` 重置由 `generation` 解释 | 源层基线重置，不报缺口；捕获的 `generation` 变化计入 manifest（可选） |
| Edge 旧版本/未启用镜像 | 正常录制 | `/mirror/status` 404/403；PC 明确提示不可用，不开始镜像；不降级到 UDP/`/history/samples` | 无镜像文件；不影响既有归档 |
| 镜像 token 错/被撤销/不在允许列表 | 正常录制 | 401/403；PC 停止并提示；不重试风暴 | 已有文件保留；状态 `failed/disabled` |
| PC 时钟跳变/时区变化 | 正常录制 | 不影响 `source_us`/seq/游标/排序；PC `received_at_ms` 会跳，仅记录 | 若 Edge 锚点可得，`time_ms` 仍按 Edge 锚点；否则 `time_estimated=true` |

---

## 4. 性能、带宽与降级

> 本节先给**可核对基线**，再给**镜像估算/预算**。除 `_local/audit/perf-bench.md` 的 PC 合成写入数字外，镜像的 CPU、延迟、带宽均为设计估算，**尚未实测**；不得写成板端结论。

### 4.1 已知基线（PC 合成写入，非板端）

来自 `_local/audit/perf-bench.md`（Windows PC，真实 `Recorder`/`History` 写入路径，合成样本；PC 当时有并发负载；未在香橙派/真机实测）：

| 场景（Edge 本地权威录制） | 样本 | MCAP | 丢弃 | CPU（单核） | 峰值工作集 | 备注 |
| --- | ---: | ---: | ---: | ---: | ---: | --- |
| 8ch×100Hz×60 s | 48,000 | 2.90 MiB | 0 | 4.5% | 41.2 MiB | 约 63.36 B/样本；队列峰值 2/128 |
| 32ch×100Hz×60 s | 192,000 | 11.60 MiB | 0 | 7.0% | 41.1 MiB | 63.37 B/样本 |
| 32ch×1kHz×60 s | 1,920,000 | 115.98 MiB | 0 | 34.5% | 40.8 MiB | 63.34 B/样本；队列峰值 6/128；drain 156 ms |

- 每样本约 **63.3 B**（固定 31 B 记录/时间戳结构 + JSON 值；随值文本 59–74 B 波动）；32ch×1kHz 约 **2.0 MB/s 磁盘写入 ≈ 6.8 GiB/h**（范围 6.4–7.9 GiB/h）；8ch×100Hz 约 **174 MiB/h ≈ 4.08 GiB/天**；32ch×100Hz 约 16.3 GiB/天。
- 写线程是双份 `json.dumps` + 每样本两次缓冲写；这是 Edge 权威录制的成本，**镜像不会改变它**。PC 镜像若写同样格式，也会在 PC 上产生同量级 MCAP 写入（32ch×1kHz 约 6.8 GiB/h；等于在 PC 上再存一份），PC 侧需独立容量预算。
- 历史查询很重（32ch×1kHz×10 s 约 2.0–2.35 s/218–244 MiB；60 s 外推 12–14 s/1.3–1.45 GiB；无 session 过滤会扫全部历史；Edge HTTP 路由同步执行占用事件循环）。**这是不用 `/history/samples` 做实时镜像、以及补齐必须在会话结束后做的直接理由。**

### 4.2 镜像流带宽（SCSF v1 按当前原型估算）

SCSF 样本记录头 `<HBB16sIIIQ>` = **40 B**（channel 2 + type 1 + size 1 + var_key 16 + generation 4 + mcu_seq 4 + seq 4 + source_us 8）+ 值字节（1/2/4/8 B）。每帧 52 B 开销；BATCH 头 2 B + 每条样本的记录；分片/帧开销按 16 KiB 帧约 0.3–1%；按 32k 样本/s 计：

| 场景 | 样本/s | 单样本（F32/U32 典型 4 B） | 未压缩线速（估） | 10 s 环占用（估） | 备注 |
| --- | ---: | ---: | ---: | ---: | --- |
| 8ch×100Hz（阶段 1） | 800 | 44 B | **~38 KB/s ≈ 0.30 Mbit/s** | ~0.36 MiB | 20 ms 批 16 样本：758 B/帧 × 50 批/s；100 ms 批约 80 样本更省开销 |
| 32ch×100Hz | 3,200 | 44 B | ~140 KB/s ≈ 1.15 Mbit/s | ~1.4 MiB | 可用于过渡档 |
| 32ch×1kHz（阶段 2，F32） | 32,000 | 44 B | **~1.41 MB/s ≈ 11.3 Mbit/s** | **~14 MiB** | 20 ms 批 640 样本、body 28,162 B → 2 个 16 KiB 分片；未计 zlib |
| 32ch×1kHz（阶段 2，F64 全宽） | 32,000 | 48 B | ~1.54 MB/s ≈ 12.3 Mbit/s | **~15 MiB** | 全 F64 的上限；未计 zlib |

说明：以上按 `sample_stream.py` 最终 v1 的 40 B 记录头（含 16 B key、generation、mcu_seq、流 seq）+ 4/8 B 值 + 52 B/帧与 16 KiB 分片估算（SCSF 独立原型给出：32ch×1kHz F32 20 ms 批 1,413,300 B/s ≈ 11.31 Mbit/s，F64 ≈ 12.33 Mbit/s；8ch×100Hz 37,900 B/s ≈ 0.303 Mbit/s）。这是百兆/千兆 LAN 可承受但非“省带宽”的编码；**未计 TCP/TLS/HTTP 外壳**。**可选的后续优化**：channel 表 + 组块（同组共享 seq/source_us 只写一次）可把 32ch×1kHz 降到约 0.3–0.4 MB/s；需要改 SCSF 记录编码/版本，不在 MVP；不得为了省带宽降低采样率或丢样本。zlib（阶段 2 可选）是另一种降带宽手段；原型的合成重复数据压缩收益不等于真实信号，必须实测收益/CPU 后再默认开启。

### 4.3 回放环与内存

- 阶段 2 建议 `ring_bytes=16 MiB`、`ring_seconds=10`，两者先到先淘汰；32ch×1kHz 满速约 10 s 即占满（约 14–16 MiB），8ch×100Hz 受 `ring_seconds=10` 限制约 0.36 MiB。阶段 1 默认用 `ring_bytes=4 MiB`（§5.3）。环内存是 Edge 上镜像的唯一大头；加上编码临时缓冲，预算 **≤ 约 20 MiB**（不含现有 Python 进程/编码对象）。
- 环按已编码 BATCH 帧保存（便于原样重放与游标）；`max_response_bytes`（建议 256 KiB）≥ 单批最大编码；`batch_ms=20` 时 32ch×1kHz 每批约 28–31 KB（F32 需 2 个 16 KiB 分片），16 MiB 约 500+ 批；每批是完整 SCSF 帧组。
- Edge 只保留**当前录制会话**和最近一个已结束会话的环（结束后保留 `ring_hold_seconds=30`）；新录制开始即替换旧环。所以“保留窗口”是 `min(ring_seconds, ring_bytes/速率)`，且结束后最多 `ring_hold_seconds`。不要承诺可跨多个会话回放。
- PC 端不需要大缓冲：一次只发一个长轮询；响应内批数受 `max_bytes` 限制；写入/checkpoint 后才发下一请求；PC 内存 ≈ 当前批 + 解码缓冲 + MCAP 写缓冲（建议 ≤ 8–16 MiB）。
- 说明：SCSF 原型内置队列默认 64 批/1 MiB/2 s 且**发送即出队**，不是本设计的回放环；本设计需另建按 `frame_seq` 保留批次的 ring（或扩展队列），不能直接拿 2 s 队列当 10 s 环。原型 `resume()` 只发 GAP、不重放真实 BATCH；重连补洞由本设计 ring + 游标完成。

### 4.4 限速、降级与优先级

**硬原则：任何降级都只作用于镜像，不得改变 Edge 录制（需求/周期/槽位/MCAP/History）。**

| 触发 | 处理 | 不允许 |
| --- | --- | --- |
| 录制会话的 `recorder.demand` 估算样本率/通道数超过本档上限（阶段 1：8 通道 / 800 样本/s；阶段 2：32 / 32,000） | `mirror/status.mirrorable.ok=false` + `reason="rate_limit"`；`tail` 409；PC 显示“当前录制超出镜像档位”，不启动 | 不降采样、不抽稀、不改变 `recorder.demand`、不拒绝/停止 Edge 录制 |
| Edge CPU/写线程吃紧（镜像编码/拷贝导致 `recorder` 队列满/丢样风险，或 `Recorder` 已有 drop/高水位） | **镜像先让路**：停止为当前会话编码/发批，环置 `ended` 或 `mirrorable=false`（原因 `edge_pressure`）；PC 记缺口/结束；Edge 录制保持原优先级 | 不让 `Recorder.feed` 等待、不把镜像批塞入 `Recorder.queue`、不因镜像停掉录制 |
| 长轮询并发客户端过多 | 超出 `max_clients` → 429；已有客户端不受影响；不排队 | 不无限增线程/缓冲、不占用事件循环做同步大编码（编码应小批/上限可控） |
| PC 拉取太慢/环溢出 | 环丢最旧批；PC 得到 410/流 `seq` 缺口；记录 `partial`；PC 可按配置暂停/退出 | 不在 Edge 为慢 PC 无限缓存；不阻塞其他客户端（其他客户端仍可能因共享环淘汰受影响） |
| 压缩 CPU 不划算/PC 不接受 | `accept_zlib=0` 或收益 <20% → 发 raw（flag=0）；PC 始终按 flag 解码 | 不因压缩坏帧/丢批；不强迫原型固定 zlib 等级 6 |
| PC 磁盘剩余不足/写失败 | PC 停止拉取、收尾为 `partial/interrupted`/`pc_disk_full`；Edge 继续 | 不自动删旧镜像/Edge 历史；不把写失败重试到无限占满磁盘 |
| 镜像 token/权限问题 | 403/401 → PC 停止并提示（不重试风暴）；Edge 录制继续 | 不绕过鉴权、不改用匿名/HTTP 降级 |

**阶段 1 的限速实现建议**：`MirrorHub` 在录制开始时按 `recorder.demand` 计算 `sum(1000/period_ms)` 与 key 数；超过阶段 1 上限则 `mirrorable=false`。这样 8ch×100Hz 测试档满足，而 32ch×1kHz 在阶段 2 前不会被“半速镜像”误导。阶段 2 再开放 32ch×1kHz 并做板端 CPU/带宽实测；不达标就不上线该档。

### 4.5 延迟预算（目标，待实测）

| 组成 | 阶段 1（100 ms 批） | 阶段 2（20–50 ms 批） |
| --- | --- | --- |
| Edge `collect`/采样到 `feed` | ≤ 10–20 ms | ≤ 10–20 ms |
| 批等待（`batch_ms`） | 0–100 ms | 0–50 ms |
| 长轮询唤醒 + LAN RTT + 编码/解码 | ~5–30 ms | ~5–40 ms |
| PC 写入 OS 缓存（批原子）+ checkpoint（fsync 在后台/每 1 s） | ~5–30 ms | ~10–60 ms |
| **样本→PC 可见（写入）P95 目标** | **≤ 250 ms** | **≤ 500 ms**（V5 LAN 端到端目标 ≤1 s，留余量） |
| durable 落盘滞后 | ≤ ~1 s（checkpoint 间隔 + fsync） | ≤ ~1 s |

`time_ms` 是估算，不用于测量延迟；延迟测量用同一时钟域或 Edge/PC 校时后的 `received_at_ms - time_ms`，并记录 `time_estimated`。**以上是目标，不是实测；板端/真实 Wi-Fi 需按 §6.4 记录。**

### 4.6 PC 端 CPU/磁盘预算

- PC 侧写入同格式 MCAP 的基线在参考 PC（i7-14650HX，有并发负载）为 32ch×1kHz×60 s **34.5% 单核**；镜像客户端还要加 SCSF 解码、checkpoint/fsync、HTTP，预算目标在参考 PC 上 **≤ 60% 单核**（待实测；不是承诺）。PC 有桌面级 CPU 余量，但不能因此让 Edge 承担额外解析/同步查询。
- 32ch×1kHz 镜像磁盘约 **6.8 GiB/h**（MCAP 同格式；PC 合成基线外推）；8ch×100Hz 约 4.08 GiB/天。PC 镜像必须有独立 `min_free_bytes`（建议 ≥4 GiB 或按盘设定）与配额/人工清理策略；**MVP 不自动删除**。不要用镜像替代 Edge 的归档/保留；PC 没有磁盘时先停镜像。
- PC 镜像不建 SQLite 索引、不做实时聚合；避免把镜像接入 `/history` 查询路径导致随机读/重解析。阶段 2 的离线查询另行设计（可按会话/变量读 MCAP + gaps sidecar；大文件用分段下载/离线工具）。

---

## 5. API、权限、配置与开关

### 5.1 新增什么、不新增什么

| 方法/路径 | 角色 | 鉴权 | 用途 | 状态 |
| --- | --- | --- | --- | --- |
| `GET /api/v1/mirror/status` | 仅 Edge（`enabled=false` → 403；Host → 404） | 见 §5.2 | 发现当前是否可镜像、录制会话/锚点/channel 表/环游标/上限 | **新增，当前未实现** |
| `GET /api/v1/mirror/tail` | 仅 Edge（`enabled=false` → 403；Host → 404） | 见 §5.2 | HTTPS 长轮询，返回完整 SCSF 帧/204/410/409 | **新增，当前未实现** |
| `GET /api/v1/events` | WebSocket UI 流 | 不变（Origin） | 现有 UI 状态/样本/图像扇出 | **不改** |
| `GET /api/v1/latest`、`GET /api/v1/workspace`、`POST /api/v1/workspace` | 不变 | 不变 | 现有快照/录制控制 | **不改（快照字段/录制动作不加镜像字段）** |
| `GET /api/v1/recordings/{filename}`、`/history/*` | 不变 | `require_edit` | 现有乐观归档/查询 | **不改** |
| `POST /api/v1/mirror/*`（启停/ACK/释放） | — | — | — | **不提供**：无状态拉取，停止=PC 停止拉取；Edge 录制控制仍走既有 workspace |
| 通用 `/api/v1/stream`（WS/SSE） | — | — | — | **不新增**；如未来需要推送，另立 `/api/v1/mirror/stream` 并沿用同一语义，不与 `/api/v1/events` 混用 |

- **不把 `/api/v1/events` 改造成镜像流**，也不在它上面叠加镜像业务：它无 Bearer 配对、过载关闭、面向 UI，改动会破坏现有前端。
- **Host 不代理镜像**：`GET /api/v1/mirror/*` 只在 Edge 注册；Host（含选中远端设备的 Host）不提供镜像代理。PC 镜像客户端需直连 Edge（与 `history_sync` 一样）；Host 进程若在本机运行并持有 Edge 凭据，也可以直接把 Edge endpoint/CA/token 交给镜像客户端，但这是客户端配置，不是 Host 代理。
- **不写 `health.capabilities`**：当前固定 15 项（含 `annotations`），不加第 16 项，不靠 `version` 判断；探测方式为直接请求 `/api/v1/mirror/status`：
  - 404 → 该 Edge 没有镜像功能（旧版本/未启用路由）；
  - 403 → 有路由但未启用/调用者不在允许列表/来源或 token 不满足；
  - 200 → 可用（再读 `recording`/`mirrorable`）。
  如果未来要在 `/health` 做机器可读 discover，可加**顶层可选对象**（如 `"recording_mirror": {"supported": true, "enabled": false}`），但必须单独评审并同步 Codex 文档，**不放入 `capabilities` 列表**；MVP 不做。
- **现有 `/latest`、`/workspace` 快照不变**：不加入 `mirror` 状态/计数；不把镜像会话混入 `recording`；`/latest` 的现有字段（含 `per_key` 等既有增量）不由镜像修改。镜像的状态只在 `status`、PC manifest 和未来独立 UI 查询中出现。测试应比较镜像开/关时这两个响应的既有字段。
- **现有 `history` 不变**：不把镜像样本写进 Edge `history_*` 表；不新增 `history_sources` 字段；不变更 `record_gap`/`recorder.state()`。 
- **不新增 MCP 工具**、不改 MCP；不通过镜像接口做写入/调参/Flash。 

### 5.2 权限：复用配对 + 镜像允许列表

- 新增 `require_mirror(request)`（实现名可定）语义：
  1. `settings.mode == "edge"` 且 `mirror.enabled is True`；否则 403（Host 上路由未注册 → 404）。
  2. 若 `principal(request)` 命中 `[pairing]`（Edge + HTTPS + `Authorization: Bearer <raw token>`，SHA-256 命中）：允许仅当 `mirror.allowed_clients` **包含**该 label；空列表 = 不允许任何配对客户端（本机回环仍可 smoke）；否则 403。
  3. 否则走 `require_local(request)` 语义（仅回环、Host/Origin 检查）；通过则 `local` 可用（仅用于本机 smoke/测试）。**非回环无 token 一律拒绝。**
  4. 若带 `Origin`，仍要求与请求 Host 同源（与 `require_edit` 相同）；非浏览器客户端不要带 Origin。
- **不引入 token scope 机制**：现有 `[pairing]` 的 label 仅用于区分/撤销 token，所有配对 token 本来就能调用既有编辑 API。`allowed_clients` 只限制“谁可以读镜像流”，**不会削减该 token 原有的其他权限**；不能宣称“镜像 token 只能只读”。需要严格隔离时应单独评审 token 权限模型（不在本设计）。建议运维为镜像单独配一个 `pc-mirror` 标签的 token 并加入允许列表，以便独立撤销/审计。
- **默认值**：`[mirror] enabled=false`，`allowed_clients=[]`（即使误开 enabled，默认也拒绝所有配对客户端，除非明确列入或本机回环）。这比“默认允许所有已配对”安全，代价是运维多写一行配置。
- **HTTPS/TLS**：局域网必须 HTTPS；TLS 校验始终开启（`ssl.create_default_context`；私有 CA 通过 `ca_file`）；不提供 `verify=False`/不安全降级；客户端不跟随重定向、禁用环境代理，防 Bearer 外泄（沿用 `history_sync` 的 `_Http` 约束）。
- **Token 卫生**：token 只来自环境/权限受限文件；只在 `Authorization` 头；不写入 URL、`mirror/status`/SCSF、PC manifest/session.json/gaps/log、错误消息；服务端 `detail` 可能回显时客户端要脱敏；文档/示例不写真实 token。Edge 日志只记 principal label、状态、批次数，不记 token/Authorization。 
- **请求限制**：`max_clients`（长轮询并发上限）、`max_response_bytes`、`wait_ms_max`；超限 429/422；不因某个客户端慢/并发高影响 Edge 录制。 
- **重放/跨源**：GET 只读；无 cookie 会话；不依赖 CSRF token；`Origin` 检查；Bearer 不落在 URL/日志；不把镜像接口暴露给未配对浏览器。

### 5.3 Edge 配置（建议的 `[mirror]` 表；实现时以 `Settings` 校验为准）

当前 `settings.py` 没有 `[mirror]`；实施时建议新增 `Settings.mirror: dict`（与 `pairing` 同为 TOML 表）并在 `__post_init__`/加载时校验未知键/类型/范围，默认全关。建议默认（阶段 1 → 阶段 2 分档）：

| 键 | 默认（阶段 1） | 阶段 2 建议 | 说明 |
| --- | --- | --- | --- |
| `enabled` | `false` | 同左 | 总开关；false 时不挂 hub/tap/不建环/不编码；Edge 上路由仍存在但返回 403（旧版/未实现 404）。`enabled=true` 才允许建环 |
| `allowed_clients` | `[]` | 同左（示例 `["pc-mirror"]`） | 允许的配对 label；空=不允许任何配对客户端（本机回环仍可 smoke） |
| `batch_ms` | `100` | `20`（或实测 20–50） | 封批间隔；只影响延迟/批大小，不改采样 |
| `ring_bytes` | `4 * 1024 * 1024` | `16 * 1024 * 1024` | 回放环字节上限 |
| `ring_seconds` | `10` | `10` | 回放环时间上限；两者先到先淘汰 |
| `ring_hold_seconds` | `30` | `30` | 录制结束后保留环供 PC 收尾/续传 |
| `wait_ms_max` | `1000` | `1000` | 长轮询等待上限 |
| `max_response_bytes` | `262144` | `262144` | 单次响应软上限；≥ 单批最大编码 |
| `max_clients` | `1`（或 2） | `2` | 并发长轮询上限（共享环） |
| `compress` | `false` | `false`（实测后再开） | 允许 zlib BATCH；PC 仍需 `accept_zlib=1` |
| `max_channels` | `8` | `32` | 本档通道数上限（按 recorder.demand key 数） |
| `max_samples_per_second` | `800` | `32000` | `Σ 1000/period_ms` 的估算上限；超过 `mirrorable=false`，不抽稀 |
| `guard` | `true` | `true` | Edge 压力保护（镜像让路；不调 recorder） |
| `encoding_version` | `"scsf-v1"` | 同左 | 协议/线格式版本；不兼容变更必须升版本/新 magic |

- 不改现有 `record_*`、`client_ttl`、`pairing` 等默认；不因镜像改变 `Settings` 对 Host/Edge 角色校验。 
- 示例（仅示例，token 不写这里）：见 §5.4。 

### 5.4 PC 配置（建议 `[mirror_pc]` 表/独立文件）

| 键 | 默认 | 说明 |
| --- | --- | --- |
| `enabled` | `false` | PC 端总开关；关闭时完全不拉取 |
| `endpoint` | 必填（启用时） | 直连 Edge 根地址 `https://<edge-ip>:8765`（不带 `/api/v1`、不含 token/查询）；不回退到 Host |
| `ca_file` | 可空（沿用系统信任库/`remote_ca`） | 私有 CA PEM；HTTPS 校验始终开 |
| `token_env` / `token_file` | `SMARTCAR_MIRROR_TOKEN` / 可选路径 | raw token 来源；不写入仓库/镜像目录/manifest |
| `device_id` | 空=自动解析 | Edge-facing `device_id`；多设备必须显式；绝不用 Host `edge-…` 别名 |
| `dest` | `~/SmartCarMirror`（建议独立根） | PC 镜像根目录；不得指向 Edge 归档/`history_sync` 目录 |
| `start_mode` | `"earliest_retained"` | 或 `"live"`（只镜像从现在开始；manifest 标 `start_mode`） |
| `auto_follow` | `false` | 是否在 Edge 开始新录制时自动绑定；**不启动 Edge 录制** |
| `max_bytes` | `262144` | 长轮询响应上限（≥ Edge `max_response_bytes`） |
| `wait_ms` | `700` | 长轮询等待；可小于服务端上限 |
| `accept_zlib` | `0` | 阶段 1 为 0；阶段 2 置 1 |
| `checkpoint_interval_ms` | `1000` | durable cursor/fsync 节奏 |
| `segment_seconds` / `segment_bytes` | `60` / `128 MiB` | PC 镜像 MCAP 轮转 |
| `min_free_bytes` | 建议 `4 GiB`（按盘配置） | 低于则停止镜像，只停镜像 |
| `reconnect_backoff` | 如 0.5 s 起、上限 30 s | 仅对网络/5xx/429 退避；401/403/404/409 不盲目重试 |
| `var_keys`（保留） | `[]` | MVP 不做服务端 key 子集；镜像全部 `recorder.demand`；PC 可在本地忽略不需要的 key/不建 channel，但带宽仍按全部 demand；服务端过滤留阶段 2 |
| `authority` | 固定 `"mirror"` | 不允许配置成 `authoritative`；UI/清单必须保留标签 |

- **开关顺序**：Edge `enabled=true` + allowed_clients 包含 token，且 PC `enabled=true`，两者缺一不可；默认都关。开启镜像**不自动开始 Edge 录制**；需要 PC `start()`/auto_follow（可选）才拉取。 
- **默认不自动删除**：PC 不删除旧镜像，需人工/后续保留策略；MVP 不写自动清理。 
- 配置示例（占位符，不是凭据）： 
  ```toml
  # Edge: edge.toml（示意；不允许把真实 token 写进仓库）
  [mirror]
  enabled = true
  allowed_clients = ["pc-mirror"]
  batch_ms = 100
  max_channels = 8
  max_samples_per_second = 800
  ring_bytes = 4194304
  ring_seconds = 10
  ```
  ```toml
  # PC: mirror.toml（示意）
  [mirror_pc]
  enabled = true
  endpoint = "https://192.168.10.152:8765"
  ca_file = "C:/SmartCar/pki/ca.crt"
  token_env = "SMARTCAR_MIRROR_TOKEN"
  dest = "D:/SmartCarMirror"
  start_mode = "earliest_retained"
  ```
- 不新增 Python 依赖：PC 客户端可用 stdlib `http.client`/`ssl`（参考 `history_sync._Http` 的安全约束）或已有 `httpx`；SCSF 编解码用 `sample_stream.py`（stdlib+zlib）。不使用 `websockets`（MVP 无 WS）。 

### 5.5 `device_id`、端点与映射

- PC 镜像端点语义同 `history_sync`：`endpoint` 是 **Edge 根地址**（只到端口）；不要填 Host；不要在 URL 中带 `/api/v1` 或查询串；不要带用户名/密码。 
- `device_id` 取 Edge `workspace.devices[].device_id` / `mirror/status.recording.device_id` / Edge 会话的 `device_id`；它是 `serial-<16 hex>` 或 `<edge_id>-mcu` 等 Edge 值，**不是 Host 的 `edge-<digest>`**。PC 可用 Edge `/api/v1/workspace` 解析（多设备需显式指定）。未知 id 在 Edge 侧可能得到空结果而非 4xx（历史接口的既有语义）；镜像以 `recording_session_id` 绑定并校验 `device_id` 一致，避免选错车。 
- 多车：每个 PC 镜像会话绑定一个 Edge endpoint + 一个 `recording_session_id`；不同步合并、不跨车去重；目录按 Edge-facing device id 分区；不自动选择“任意在线车”。 
- Host 侧只能作为 PC 客户端运行环境：若镜像进程运行在 PC Host 进程中，可读取本机已保存的 Edge endpoint/CA/token（内存/凭据文件）传给镜像客户端；**Host 的 `/api/v1/mirror/*` 路由不提供代理**；Codex 经 Host 拿不到 Edge 镜像状态，除非后续单独设计 Host 本地状态端点（不在 MVP）。 

### 5.6 可观测性与审计（建议）

- Edge `mirror/status` 只读返回：当前会话、环游标/字节、`mirrorable`、最近错误（脱敏）；不暴露 token。可另加 `GET /api/v1/mirror/status` 的计数（`batches_encoded`, `ring_evicted`, `clients`, `last_error`）；不写入 `recorder.state()`/`workspace.recording`。 
- Edge 日志：`principal` label、状态码、会话短 id、批次数/字节/淘汰数；不记 token/Authorization/原始样本值。 
- PC `manifest/session/gaps` 和日志：会话/游标/计数/缺口/错误（脱敏）；不写 token。PC 可选 `sha256` 记录每段镜像文件摘要，但**不得标为 Edge 权威 hash**；它不是对 Edge 内容的证明。 
- 不增加 MCP 工具/不改变 MCP；不对镜像文件做参数写入/控制。 

---

## 6. 分阶段实施、测试与验收

### 6.1 阶段 0：当前（2026-12-16）——明确未实现

| 项 | 现状 |
| --- | --- |
| 镜像路由 | **无**：`app.py` 没有 `/api/v1/mirror/*`，没有 `/api/v1/stream`；`/api/v1/events` 仍是原 UI 流。 |
| 镜像配置 | **无**：`settings.py` 没有 `[mirror]`/`mirror` 字段；`deploy/linux/*.toml.example` 没有镜像配置。 |
| Edge 镜像数据面 | **无**：`Recorder.feed()` 没有镜像 sink；没有 `MirrorHub`/回放环/游标/`status`/`tail`。 |
| PC 镜像写入 | **无**：没有 `mirror_client`/`MirrorWriter`/PC 镜像目录/checkpoint/gaps；`history_sync.py` 只做归档，不产实时流。 |
| 协议原型 | `gateway/smartcar_debug/sample_stream.py` 是并行子任务的**独立 SCSF 原型**（线格式/接口已冻结，尚未接 app/Edge/MCAP；测试/文档已落盘）；不是已交付的镜像功能。 |
| 测试 | **无镜像测试**；`tests/` 没有 `test_mirror*`；现有全量回归与 E2E 脚本不覆盖镜像。 |
| 能力/文档 | `health.capabilities` 为 15 项（含 `annotations`，无 mirror 项）；`Codex-后端接入清单.md` §6 明确“PC 镜像录制未实现”；`PC端历史同步设计.md` 明确“未做实时镜像录制”。 |
| 本次交付 | **仅新增本设计文档**；未改源码/测试/前端/E18，未烧录、未连真机、未 Git commit。 |

**在看到 §6.2/§6.3 验收通过并合并实现之前，任何 UI/文档/汇报都不得把 PC 镜像描述为可用功能。**

### 6.2 阶段 1：只读低速率镜像 MVP（8ch×100Hz）

**目标**：在不改变 Edge 权威录制与既有 API 的前提下，打通“Edge 录制 → 有界环 → HTTPS 游标长轮询 → PC 镜像 MCAP/缺口/checkpoint”的最小闭环；速率档 8ch×100Hz；只读；不接 UI/Codex/MCP；不压缩；不补齐。

**建议交付物（实施时；本文不创建这些文件/改动）：**

| 侧 | 文件（建议） | 内容 |
| --- | --- | --- |
| Edge | `gateway/smartcar_debug/mirror.py`（新） | `MirrorHub`/`MirrorRing`、会话/游标/环/淘汰/结束保留、`mirrorable` 限速、与 SCSF 编码器/解码器配合；尽量只依赖 stdlib + `sample_stream.py` |
| Edge | `app.py`、`workbench.py`、`recording.py`、`settings.py` | 新增只读路由与 `require_mirror`；hub 生命周期；`Recorder.feed` 成功后非阻塞 tap；`[mirror]` 配置校验。**写线程/History/remote/serial 不改。** |
| PC | `gateway/smartcar_debug/mirror_client.py`（新） | 直连 Edge：status 探测/会话绑定/长轮询/SCSF 解码/MCAP 写入/checkpoint/缺口/退避；安全 HTTP/TLS/token；可另加薄 CLI（非必须） |
| 测试 | `tests/test_mirror_protocol.py`、`tests/test_mirror_edge.py`、`tests/test_mirror_client.py`（名称可定） | 见 §6.4；`unittest`/`TestClient`/临时目录/MockTransport，无真实板子；协议部分可复用 `tests/test_sample_stream.py` |
| 文档（实施时另行） | P1/Codex/历史同步边界/文档地图 | 实现后同步“已实现”/探测方式/未实现边界；**本任务不改这些文档** |

**阶段 1 范围：**

1. Edge hub：`enabled=true` 时随录制启动建环，接受 `Recorder.feed` 成功入队的 `(generation, selected)`；按 `demand` 映射到稳定 `channel`；SCSF `seq` 由编码器按通道分配；`mcu_seq=sample[1]`、`generation`、`source_us=sample[2]`；`var_key` 16B；值类型来自索引/变量编码；`START` 锚点优先取 Edge History，未就绪用 fallback 并标记。
2. 环/游标：`frame_seq`、`first/oldest/latest`、环淘汰、`END`+保留、`status`/`tail`、204/410/409/429/403/404；限 8 通道/800 样本/s；不允许超过档位。
3. PC 客户端：先 `status` 再 `tail`；SCSF 解码；MCAP 同 Edge 子集；`manifest/session/checkpoint/gaps`；durable cursor/fsync；恢复/去重/缺口分类；token/TLS 卫生；不调用录制控制、不写 Edge。
4. 不实现：zlib 压缩、32ch×1kHz、回填、Host/Codex/前端/MCP 接入、事件/LOG/调参镜像、PC SQLite 索引、WS 推送。 

**验收（M1；全部通过才可进入阶段 2；真机项若条件不具备按 §6.4 记“待测”而非通过）：**

- **M1-A 既有回归**：现有全部 `unittest` 通过。**lead 在 2026-12-16 04:38 给出的当前基线：全量 899 tests OK（2 skip，其他 Agent 完成后）**；本设计任务未运行测试，实施时以实际全量输出为准；不得删除/放宽既有测试；既有路由响应兼容。 
- **M1-B 隔离**：同一种子下镜像开/关，`Recorder` 的 `written`/`dropped`/`gaps`/`segments` 与 Edge MCAP 样本身份集合一致；`/workspace` 快照与 `/latest` 的既有字段相等；`/demand` 无 `mirror` consumer；`recorder.state()` 字段不变；镜像 sink 抛错/人为慢不改变 `Recorder.feed` 返回值与 Edge 结果。 
- **M1-C 端到端正确性**：8ch×100Hz、模拟 60 s（48,000 个标量样本）录制：Edge 0 dropped/0 gap；镜像 0 流缺口/0 外层缺口/0 重复；PC MCAP 可被 `history.read_mcap` 读取，样本数/每 `var_key` 计数/`mcu_seq`/`source_us`/`generation`/值与 Edge 权威 MCAP 对应（按身份比对）；channel 元数据、时间锚点/time_ms 与 Edge 历史一致（`time_estimated` 如实标记）。 
- **M1-D 恢复/缺口**：暂停 ≤ 环 → 重放无缝；暂停 > 环 → 410/outer gap、后续流/源 gap 记录、`partial`；kill PC 后从 checkpoint 续（无重复/无覆盖、旧 `.incomplete` 保留、新段续写）；错误 checkpoint/cursor → 不猜、不覆盖；Edge stop → END 收尾；Edge 重启/换会话 → 不混合；改配置 generation → 不误报源缺口。 
- **M1-E 权限/安全**：无 token/错 token/不在允许列表/未启用/旧 Edge/Host/Origin 不符的矩阵符合 §5；token 不出现在日志/manifest/gaps/错误；TLS 校验失败不降级、不跟随重定向、不走环境代理；镜像接口不能触发 `record_start/stop` 或改需求。 
- **M1-F 性能（记录，不仅是通过/失败）**：8ch×100Hz、60 s 在参考 PC + 模拟 Edge 上：P50/P95/P99 样本→PC 写入延迟（目标 P95 ≤250 ms，§4.5）、PC CPU/RSS、Edge CPU 增量、带宽（目标 ≤~50 KB/s 含开销）、PC MCAP 字节；**香橙派 + 真实 E18 的 8ch×100Hz 60 s**：Edge `dropped=0`、镜像样本身份对齐、Edge 录制 CPU 增量（目标 ≤2% 单核；不达标要记录并评估）、内存稳定；记录版本/哈希/环境；未做则明确“板端待测”。 
- **M1-G 退出判据**：M1-A~F 的自动化部分全绿；SCSF 原型冻结后与本设计字段一致（§2.2 前提）；没有未决 P0 问题；实施后文档/边界更新；才可开始 32ch×1kHz。 

### 6.3 阶段 2：32ch×1kHz、压缩与加固

**进入条件**：阶段 1 通过；SCSF 原型/字段已冻结并与本设计一致；PC 合成 32ch×1kHz 基线已知（§4.1）；有可用的香橙派/真实 E18 条件做板端测量（否则只能停留在模拟结论，不能宣称真机/板端通过）。 

**范围：**

1. 开放 32ch×1kHz 档（`max_channels=32`、`max_samples_per_second=32000`、`batch_ms` 20–50、`ring_bytes=16 MiB`）；实测 Edge 录制 + 镜像并存时 `Recorder` 无新增 drops/gaps；必要时加 `guard`（镜像让路）。 
2. 可选 zlib（`accept_zlib`）；至少 20% 字节节省且 Edge CPU 在预算内才默认开；否则保持 raw。 
3. 多客户端（`max_clients`）与游标 410 行为；结束保留与快速收尾；长轮询在慢客户端下不拖累 Edge。 
4. 回填（可选 2b）：会话结束后用 Edge 权威 MCAP/`history_sync` 补镜像缺口（另写 heal 段，身份去重，provenance；只补 Edge 确认存在的样本；不覆盖；不在录制中做重查询）。未实现则文档/UI 明说“不自动补齐”。 
5. Host/Codex/UI 接入（可选 2c）：先独立只读状态端点（不与 Edge `/api/v1/mirror/status` 混名）；按 §7.3 的文案；不改 `/latest`/`/workspace` 快照；`history_sync` 归档路径不被镜像占用。 
6. 可选：如确需 Edge 主动推送，再设计 WS 绑定（同会话/游标/缺口语义、同 SCSF 帧）；不要求、不默认、不用 `/api/v1/stream` 泛化名。 
7. 不实现（本阶段仍不做）：替换/停用 Edge 录制、PC 本机 A 路径录制、事件/LOG/图像镜像、多 Edge 聚合、PC SQLite 查询服务、静态加密、自动删除/保留策略、MCP 工具、UDP/SSE 镜像。 

**验收（M2；必须记录实测，未测项不得写通过）：**

- **M2-A 32ch×1kHz×60 s**：Edge 60,000 组、1,920,000 标量；`Recorder.dropped/gaps` 不因镜像增加（基准 0）；镜像流/外层 0 缺口、0 重复；PC 镜像样本身份/值与 Edge 权威 MCAP 一致（离线比对，**不在录制中调用重查询**）；PC MCAP 字节约 116 MiB（同 Edge 格式）；manifest 记录完整元数据/锚点。 
- **M2-B 10 分钟持续**：32ch×1kHz×600 s（19.2M 标量，约 1.16 GiB MCAP）；Edge/PC 内存、环、CPU、磁盘稳定；无 recorder drops；PC 段轮转正常；**不执行整会话 `/history/samples`**（按现有基准不可行）；用离线 MCAP/分段验证。 
- **M2-C 性能预算**：样本→PC 写入 P95 ≤500 ms（LAN；目标，记录实际 P50/P95/P99）；durable 滞后 ≤1 s；镜像带宽未压缩 ≤~1.8 MB/s；Edge 镜像增量 CPU 目标 ≤10% 单核（香橙派实测；不达标不得上线 32ch 档）；PC 镜像客户端 CPU 目标 ≤60% 参考 PC 单核；记录环境/并发负载；PC 磁盘 6.8 GiB/h 预算。 
- **M2-D 故障注入**：2 s/10 s/15 s 暂停、断网、kill -9、断电模拟、PC 磁盘满/慢、Edge 配额/磁盘停止、设备断开、MCU 复位、录制中改配置（generation）、token 撤销、Edge 重启、旧会话 410/占位、并发两 PC（慢客户端不影响快客户端到环淘汰允许范围）；结果不得改变 Edge 权威录制。 
- **M2-E 压缩**：若开，压缩/解压/坏帧/炸弹测试；实测字节节省与 Edge CPU；<20% 或超预算则默认关；PC 始终兼容 raw/compressed。 
- **M2-F 回填**：若实现，只补 Edge 权威完整段、身份匹配、不覆盖、provenance、`healed` 标记、离线验证；下载限速与查询成本记录；未实现则在文档/UI 明确。 
- **M2-G UI**：按 §7.3 状态/文案验收；无“镜像=车端录制”误导；停止镜像不调用 `record_stop`；快照/latest 不变；无镜像权限的用户看不到可操作按钮。 

### 6.4 测试与验收矩阵（供实施直接建用例）

**约定**：继续使用 `unittest`（仓库没有 pytest）与 FastAPI `TestClient`；临时目录/临时 SQLite；`MockTransport` 或直接 `Recorder` 喂样本；不依赖真实板子/串口/香橙派；性能/真机单独脚本/记录，不塞进默认单测。现有全量命令（实施后应包含新测试）：

```powershell
$env:PYTHONWARNINGS = "ignore"
$env:PYTHONPATH = "gateway"
python -m unittest discover -s tests -p "test_*.py"
# 新模块定向（名称以实施为准）
python -m unittest tests.test_mirror_protocol tests.test_mirror_edge tests.test_mirror_client -v
```

| 类别 | 必测用例（建议） | 通过标准 |
| --- | --- | --- |
| 协议/编码 | `Recorder.feed` 元组 → `Sample`：16B `var_key`、`generation`、`mcu_seq`、`source_us`；int/uint/float/NaN 值；SCSF 编解码、分片、粘包、CRC 错误、zlib 开关、截断/畸形/超限；`frame_seq` 跨帧递增、BATCH 游标；通道 `seq` 回绕 | 坏输入只丢帧/批并记账，不崩溃、不产出伪样本；与 `tests/test_sample_stream.py` 不重复/不冲突 |
| 缺口语义 | 流 seq 跳变 vs 显式 GAP；`mcu_seq` 跳变但流 seq 连续（Edge 丢样）；generation 变化不报缺口；重复/迟到/回绕/半区；多变量共享 `mcu_seq`；外层 410 区间；`gaps.jsonl` schema/上限/汇总不重复计数 | 三类缺口分别落账；不把镜像缺口写成 Edge 缺口；无伪样本 |
| 环/游标/HTTP | `status` 形状/空录制/结束保留/新会话替换；`tail` 200/204/410/409/429/403/404；`first/oldest/latest`；`after_frame_seq=0`、`oldest-1`、latest、超前；多批/跨响应分片；`max_bytes`/`wait_ms`；多客户端独立游标 | 410 返回准确游标；不静默跳过；不提前 ACK；新会话不混合 |
| 权限/TLS | 无/错 token、允许/不允许 label、未启用、Host、旧路由、Origin、回环；token 不泄漏（日志/manifest/错误/`repr`）；坏 CA/主机名；HTTP 不降级；重定向/代理禁用 | 与 §5 矩阵一致；安全失败不重试/不降级 |
| 隔离/回归 | 镜像开/关同种子：Recorder `written/dropped/gaps`、Edge MCAP 字节/身份一致；sink 异常/慢；`/demand` 无 mirror consumer；`/workspace`/`/latest`/`recorder.state()` 既有字段相等；无新增 Edge `history_events` | 权威录制与既有 API 不受影响；测试在镜像功能禁用时也全通过 |
| PC 写入/恢复 | PC MCAP 被 `read_mcap` 读取；channel/seq/source_us/generation/value；`source`/`end` 元数据；段轮转/`incomplete`；checkpoint durable vs fetch；模拟崩溃后续传/去重/冲突；checkpoint 缺失/损坏；gaps sidecar；`manifest` 原子写 | 无重复 MCAP 记录、无覆盖；`complete/partial/interrupted` 判定正确；重启在环内无缝、环外显式缺口 |
| 端到端 | 真实 `app.py` + MockTransport（TestClient/临时进程）：8ch×100Hz 短录（≥10 s 级；60 s 可单独脚本）→ 录制开始/镜像拉取/停止；Edge 权威 MCAP 与 PC 镜像身份比对；`time_ms`/锚点对比；旧 Edge 无路由；`/events` 不被占用 | M1-C/M1-D 通过；不依赖真机 |
| 故障注入 | §3.7 矩阵逐项；暂停 ≤/>环、断网、PC kill/断电模拟、磁盘满、Edge stop/配额/设备断开/重启、generation 改变、token 撤销、多客户端 | Edge 录制始终不受影响；镜像状态/缺口如实；无静默丢/重复 |
| 性能（单独脚本） | PC 合成：镜像开/关的 Edge 录制 CPU/RSS/丢弃；PC 客户端 CPU/RSS/延迟/带宽/磁盘；香橙派 smoke → safe → 32ch×1kHz；记录 `nproc/free/df/负载` 与源码哈希 | M1-F/M2-C 目标；未测项标“待测”；不得用模拟结论冒充板端 |
| 真机/现场（条件具备） | 香橙派 + 真实 E18：8ch×100Hz×60 s；32ch×1kHz×60 s 与 ≥10 min；断网/重连/断电式 kill；与 E2E 现有短录制脚本区分（镜像不创建/停止他人录制） | 专项记录；没有硬件时只记录“待测/未执行”，不写成通过 |

**证据记录要求（每轮）**：环境（PC/板端、Python、源码 SHA-256、是否有并发负载）；Edge `recorder.state()`（各计数/原因）；PC manifest/gaps 摘要；样本身份一致性的比对方法（离线读 Edge MCAP/PC MCAP，不靠重查询）；延迟分位定义与原始数据；CPU/RSS/磁盘/带宽；故障注入时间线；未覆盖项。**模拟、PC 合成、香橙派、真机分栏。**

---

## 7. 与现有 history_sync / PC 归档的差别；Codex UI 提示

### 7.1 与 `history_sync.py` / PC 归档的差别

| 维度 | PC 历史归档（`history_sync.py`，当前原型） | PC 在线镜像（本文，当前未实现） |
| --- | --- | --- |
| 时机 | **录后**：会话结束后拉 `/history/*`、下载已关闭 MCAP；也可归档已存在的历史 | **录制进行中**：订阅当前 `recorder.session` 的已接收样本 |
| 数据源 | Edge 权威历史索引与 MCAP 文件（`/history/*`、`/recordings/{filename}`） | Edge `Recorder.feed` 已入队的 `recorder.demand` 样本（经 SCSF/HTTP 游标流）；不扫描 MCAP |
| 产物 | 逐字节复制 Edge MCAP + `session/segments/manifest/events/samples(可选)`，保留 Edge 会话/分段身份 | **PC 自己写**的同格式 MCAP（`mirror_session_id` 新会话）+ `manifest/checkpoint/gaps`；字节不等于 Edge 段；有镜像缺口语义 |
| 权威性 | 归档权威原件；manifest/本地 SHA 基线用于完整性/跳过；不能替代 Edge 原件 | **副本**（`authority:"mirror"`）；可缺口；**不能替代归档或 Edge**；PC 不把它返回为 Edge `/history` |
| 完整性/校验 | 分页完整枚举、段大小/可选服务端 hash、本地 SHA-256、`.part`/原子 rename；默认不拉 samples | 流 `seq` + `mcu_seq`/`generation` 对账、CRC32、游标续传、checkpoint/去重、gaps sidecar；不保证等于 Edge |
| 断点/补齐 | 归档重跑/分段跳过；下载 Range 当前未支持（无 Range 从头）；`include_samples` 默认 False | durable cursor + 环重放；环外 410/缺口；阶段 2 可选从 Edge 权威 MCAP 回填（另写 heal 段） |
| 接口/接线 | stdlib-only、`HistorySync` Python API（+独立包装脚本另计）；**未接 app/前端/MCP**；直连 Edge；当前下载约 0.5 MiB/s | 需新增 Edge 只读 `/api/v1/mirror/*` + PC 客户端；**未实现**；直连 Edge；不新增依赖（SCSF stdlib） |
| 存储目录 | `<dest>/<device>/sessions/<edge_session>/...` | 独立 `<mirror_root>/<edge_device>/<edge_session>/mirror-<mirror_session>/...`；不混入归档目录 |
| 与对方关系 | 用于“把 Edge 已录好的权威数据搬回 PC 并长期保存” | 用于“录制进行中在 PC 尽早留一份可缺失副本”；录后仍应使用/保留 `history_sync` 归档权威原件 |

**建议的产品口径**：`history_sync` 和 PC 镜像不是二选一。**正式归档/长期保存用 `history_sync`（权威原件）**；镜像用于“录制进行中就有一份 PC 副本/低延迟查看/Edge 故障时的临时留底”，**不能**拿镜像冒充归档或官方历史。两者可同时开启（各自目录/各自开关），PC 磁盘按两份预算。镜像有缺口时，会话结束后用 `history_sync` 归档权威原件才是正式补齐；本文 §3.5 的自动回填是可选增强，且仍不覆盖镜像/不写 Edge。 
> 另：`history_sync.py` 的 `include_samples` 默认已为 `False`（第三轮加固；以源码/`PC端历史同步设计.md` 当前版为准）；它的下载限速、无 Range、服务端 hash 缺失等边界不因镜像而改变。本文不修改 `history_sync`。 

### 7.2 什么时候用哪个

| 用户意图 | 建议 |
| --- | --- |
| 录完把车端权威数据拷回 PC、长期留档/校验 | `history_sync`（或现有 `/recordings` 下载） |
| 录制进行中想实时看到数据/在 PC 留即时副本 | PC 镜像（未来实现；8ch×100Hz 先行） |
| PC 镜像缺了一段，确认车端还在/已完整 | 先看 Edge 权威历史；会话结束后用 `history_sync`/`/history/*`；不要用镜像覆盖 Edge |
| 只想看图/临时监看，不保存 | 现有 Host `RemoteTransport` UDP/Web 显示；不要为“显示”开镜像录制 |
| Edge 没开镜像/不支持 | 用现有 Edge 录制 + `history_sync` 归档；不要降级用 `/history/samples` 轮询冒充实时镜像 |

### 7.3 Codex / 未来 UI 提示

> 对象：VS Code 插件（Codex）、未来 Web/桌面 Workbench UI 的录制区域。**本任务不改插件/前端**；以下是接入口径与文案建议，实施后需同步 `Codex-后端接入清单.md` 与相关 API 文档。

#### 7.3.1 当前（镜像未实现）

- **不要**在 UI 增加 `PC 镜像录制` 开关/按钮/状态请求；不要因为 `health.capabilities` 里没有 `mirror` 就显示错误；不要尝试用 `history_sync` 冒充镜像。
- 录制入口保持现状：**录制只在数据源所属 Edge**；Host 本机设备 `record_start/stop` 仍 422；Host 远端设备走现有代理。
- 如必须提前给用户路线图，只能静态显示：`PC 在线镜像录制（设计稿，当前未实现）`，**禁用、无点击动作、不发网络请求**；不要写成“Recording/已支持”。
- 历史页仍只读 Edge `/history/*`；`history_sync` 归档库不作为 Edge 历史来源；镜像文件不走官方历史接口。
- 不把 `snapshot.recording`/`recorder.state()` 当镜像状态；当前没有镜像字段。 

#### 7.3.2 实现后的发现方式

| 探测 | 结论/UI |
| --- | --- |
| `GET <edge>/api/v1/mirror/status` 200 | 镜像可用；读 `recording`（null/active/ended）、`mirrorable`、`ring`；再有 PC 镜像客户端状态才显示“镜像中/缺口” |
| 403 | 当前 Edge 未启用镜像，或本 token 不在允许列表/来源不满足；显示“无权限/未启用”，不要显示“录制失败” |
| 404 | 当前 Edge 版本无镜像功能（或 Host 无代理）→ 不显示镜像控制；只显示车端录制 |
| 401/网络错误 | 提示鉴权/连接问题；车端录制状态独立；不要重试风暴 |
| 200 但 `mirrorable.ok=false` | 显示“当前录制超出镜像档位（原因）/未镜像”，不显示为已镜像；不可自动降采样 |
| 200 但 `recording=null` | “当前没有车端录制，无可镜像会话”；不要自动开始车端录制 |

- **不要只靠 `health.capabilities`/`version` 判断**：按路由探测；若经 Host 访问而 Host 不代理镜像，插件拿不到 Edge 状态时显示“请在本机镜像工具/PC 端查看”，不要伪造“已启用”。 
- PC 镜像客户端自身的状态（本地）与 Edge `mirror/status` 是两回事：未来 Host 若要暴露本地镜像状态，应使用独立端点/字段（如 Host 本地 `GET /api/v1/pc-mirror`），**不要复用 Edge `/api/v1/mirror/status` 的语义**，也不要放进 `snapshot.recording`；MVP 不提供。 

#### 7.3.3 建议的 UI 状态与文案（实现后）

录制区域分主次两行/两张卡片：**主**=车端录制（权威，来自 Edge 现有 `recording`/`snapshot.recording`）；**次**=PC 镜像（副本，来自 PC 镜像客户端状态，弱化显示）。不要合并计数。

| 车端录制（Edge） | PC 镜像 | 建议显示（固定文案可按产品微调） |
| --- | --- | --- |
| 录制中 | 未启用/未开始 | `车端录制中（权威）`；不显示镜像错误；可显示轻提示“PC 镜像未开启” |
| 录制中 | 连接中/启动中 | `PC 镜像连接中…（副本）`；主状态仍“车端录制中” |
| 录制中 | 镜像中 | `PC 镜像中（副本）· 已接收 N 样本 · 缺口 G 处`；弱化徽标“副本/不替代车端” |
| 录制中 | 有镜像缺口 | `PC 镜像有缺口（PC 网络/回放环）；车端录制不受影响`；缺口数用 manifest 的镜像/外层计数，不显示成车端 gap |
| 录制中 | 镜像已停止/失败 | `PC 镜像已停止/失败（原因）；车端录制继续` |
| 录制中 | 镜像进程不可达 | `PC 镜像未连接；车端录制正常`；不显示成车端离线 |
| 已停止 | 镜像完整收尾 | `车端录制已停止（原因）；PC 镜像副本完整收尾（不代表车端校验通过）` |
| 已停止 | 镜像部分/中断 | `车端录制已停止（原因）；PC 镜像副本不完整（缺口/中断）` |
| 已停止 | 未启用/无镜像 | `车端录制已停止（原因）；无 PC 镜像` |
| 未录制 | — | `未在录制`；不显示“PC 镜像录制中” |

**按钮/控制权文案：**

- 主按钮仍为现有 `开始/停止车端录制`（按原权限、原 action）；确认/提示写明会终止镜像副本。
- 若未来提供 PC 镜像控制（由 PC 客户端/本地端点实现）：`开始 PC 镜像`、`停止 PC 镜像（仅停止副本，不影响车端录制）`；**停止镜像绝不能调用 `record_stop`/改动录制需求**。
- 不提供“停止镜像并停止车端录制”的合并按钮；若产品坚持，必须二次确认并明确等价于两个独立动作。
- 镜像状态为副本：不使用与“车端录制中”相同的红色主录制圆点/主标语；用次级徽标 `副本`、`不替代车端`；没有镜像时不得让用户误以为没在录制。
- 缺口文案：`PC 镜像缺口：N 个区间（镜像副本缺失，车端录制不受影响）`；若同时有 Edge 权威 gap（来自 Edge 历史），单独显示，措辞为 `车端录制缺口（Edge 权威）`，不混用。 

#### 7.3.4 历史/归档页的提示

- 历史查询仍只走 Edge `/history/*`；镜像 MCAP 不是 Edge 历史，不进入历史列表/导出接口；未来若提供“查看 PC 镜像副本”，独立入口并标 `副本（可能缺口）`、`镜像会话 id`、`缺口数`、`本机文件路径`。
- `history_sync` 归档仍标 `归档（权威原件副本）`；不要把镜像标成“归档完成”。
- 镜像 `complete` 只表示“副本收齐（无镜像/外层缺口）”，**不等于**“与 Edge 权威一致/校验通过”；UI 不显示“已校验/完整备份”之类超出语义的文案。
- 用户问“录制在 PC 吗？”：当前标准答案：**“录制在 Edge（车端）；PC 可以做归档，在线镜像还是设计稿、当前未实现。”** 实现后按实际：`车端录制（权威）+ PC 镜像（可选副本）`。 

#### 7.3.5 错误/不要做清单

- 不要把镜像 403/404 显示成“车端录制失败/设备离线”；不要自动重试 401/403/404/409；不要用 `/history/samples` 轮询替代镜像；不要在 Host 本地设备上尝试 `record_start` 来“启动镜像”；不要在镜像未实现时显示可用开关或写入 `recording.capabilities`；不要用 `version` 猜功能；不要把镜像文件放进归档/Edge 历史目录；不要声称镜像“无损/实时保证/比车端更全”。 

---

## 8. 未决问题、风险与变更边界

### 8.1 需 lead/实施前拍板的事项

1. **SCSF 是否作为唯一镜像线格式。** 当前 `gateway/smartcar_debug/sample_stream.py` 已按本设计补齐 16B `var_key`、`generation`、`mcu_seq`、流 `seq`、锚点与 GAP；但它是并行子任务的独立原型，尚未接 app/Edge/MCAP（文档 `docs/样本流协议原型.md` 已落盘；接口/字段自 04:14 后未再变）。实施时应将其冻结为 v1 或明确做一层适配；**不要另起第二套记录格式**。若冻结字段再变，以本设计 §2.1/§2.2 的字段要求为准并更新原型/文档。 
2. **PC 镜像客户端的归属。** 建议先做独立 PC 模块/薄 CLI（不接 Host 前端/Codex），阶段 2 再决定是否集成到 PC Host 进程/Workbench UI；若集成，需单独设计 Host 本地镜像状态端点，不复用 Edge `/mirror/status`、不改快照。 
3. **权限模型。** 是否接受“复用 pairing + allowed_clients，现有 token 无 scope”的方案；若要求“镜像 token 只能只读”，需要单独立项做 token scope（本设计不包含）；MVP 建议独立 `pc-mirror` 配对 label + 允许列表 + 默认关闭。 
4. **锚点就绪策略。** 是否接受在 Edge History 锚点未生成时先用 SCSF fallback 锚点（标 `time_estimated=true`），还是让 hub 有界等待锚点后再发 START；两者都要保证重连锚点不变。推荐“优先等待短时间，超时 fallback 并明示”。 
5. **回填是否纳入阶段 2。** 建议作为可选 2b；不纳入也不影响镜像基本价值，但 UI/文档必须说清“不自动补齐”。若做，先定“只补 Edge 权威完整段、另写 heal 段、不覆盖”的规则。 
6. **PC 镜像是否进入 UI/Codex、由谁提供本地状态**（阶段 2c）；在未实现前不应有开关/能力项。 
7. **是否给 `/health` 增加镜像发现字段**；MVP 建议不加，按路由探测；若加，只做顶层可选对象并同步 Codex 文档，不加进 `capabilities` 列表。 
8. **环/限速默认值**（`ring_bytes`、`ring_seconds`、`batch_ms`、阶段 1 上限 8/800、阶段 2 32/32000）需在板端实测后冻结；本文给的是起点。 
9. **PC 镜像磁盘/保留**：MVP 不自动删除；长期是否做保留/环形清理、是否给镜像单独配额，另行设计。

### 8.2 主要风险与缓解

| 风险 | 说明 | 缓解 |
| --- | --- | --- |
| 香橙派/真实串口 CPU 未知 | 现有 PC 合成基准只证明 PC 写线程能跟上；OrangePi、真实串口吞吐/中断、SD 卡 fsync 未测；镜像 tap/编码/环会增加 Edge 成本 | 阶段 1 先 8ch×100Hz；板端实测；`guard` 让镜像先让路；32ch 档不达标不上线；不把 PC 数字当板端结论 |
| SCSF 线速偏高 | 每样本 40B 头 + 值，32ch×1kHz F32 约 11.3 Mbit/s、F64 约 12.3 Mbit/s；Wi-Fi 并发/弱网可能吃紧 | 阶段 1 低速率；阶段 2 实测；可选 zlib（实测收益）；未来 channel 表/组块优化；不因带宽降低/抽稀采样 |
| 锚点不一致 | Edge History 锚点在写线程登记，晚于 feed；fallback 锚点会与 Edge `/history/samples.time_ms` 有偏差 | 优先使用 Edge 锚点并标 `time_estimated`；同会话锚点固定；PC 本地时钟不参与样本时间；验收对比 `time_ms` 并记录锚点来源 |
| 生成号/源缺口误报 | 现有 Edge `_inferred_gaps` 未按 generation 分段；镜像源层若不按 generation 重置会误报 | PC 源层按 `(var_key,generation)` 基线；流层按 SCSF 流 seq；文档说明与 Edge 推断差异；是否修 Edge 历史另行决定 |
| 镜像与 Edge 不完全一致 | Edge 后期配额/磁盘丢弃的样本可能已在镜像；镜像也可能缺口；两边各有 gap | 不覆盖/不反向写；`authority:"mirror"`；UI 分开显示；以 Edge 为准；验收只比对共同样本并分别记账 |
| 用户误把镜像当权威/录制失败误报 | 镜像停止/缺口/403 可能被解读为车端录制失败；“PC 录制”可能被当作新的权威源 | §7.3 文案；主次状态；`副本/不替代车端` 徽标；`complete` 不等于校验；历史/归档继续走 Edge + `history_sync` |
| 环淘汰/慢 PC 丢镜像 | 回放环仅 10 s / 16 MiB；PC 慢或断线超过窗口会丢镜像尾部 | 显式 410/流/源缺口；checkpoint/重放；阶段 2 回填可选；UI 标 partial；不伪造 |
| checkpoint/崩溃恢复复杂 | 断电/进程被杀可能留下 `.incomplete`/重叠窗口；实现错了会重复或静默丢 | 先 flush/fsync 再推进 durable cursor；不追加旧段；新段续写；身份去重/冲突即停；崩溃测试；阶段 1 可先做更保守的“重启即新镜像会话 + 外层缺口”模式（不能静默当无缝） |
| 权限/token | 现有配对 token 无 scope；`allowed_clients` 只限制镜像读，不削减其他权限；token 泄漏风险 | 默认关闭 + 空允许列表；独立 label；HTTPS/TLS 校验；token 不进 URL/日志/manifest；不跟随重定向/不走代理；文档写明无 scope |
| 与并行改动/文档漂移 | 本设计写作时 `recording.py`/`workbench.py`/`app.py` 等仍在被其他任务修改；行号会漂 | 本文以符号名为主；实施前重新核对当前源码与测试基线；实现后同步 P1/Codex/历史同步/文档地图；不以旧行号改代码 |
| SCSF 原型仍是独立模块 | `sample_stream.py` + 测试 + `docs/样本流协议原型.md` 已落盘并冻结，但未接 app/Edge/MCAP；其内置队列不是回放环，`resume()` 不重放真实 BATCH | 本文已将原型定位为“独立原型/未接产品”；实施时按本设计在其上做 HTTP 绑定/ring/鉴权/MCAP；不把原型说成已实现；若接口再变先复核 |
| PC 磁盘翻倍 | 32ch×1kHz 权威 Edge 约 6.8 GiB/h，镜像再约 6.8 GiB/h；默认 Edge 16 GiB 配额 2.35 h 满 | 镜像仅按需开启、独立容量/最小剩余；MVP 自动停不删除；文档给 GiB/h 估算；长期录制需归档/保留策略（不在本设计） |
| 多客户端/公平性 | 共享环；一个慢客户端不会阻塞 Edge，但环淘汰会同时影响其他客户端；`max_clients` 限制并发 | 每客户端独立游标；`max_clients`/429；不 per-client 缓存；慢客户端自行 410/缺口；阶段 2 再评估配额 |

### 8.3 本次变更范围（明确未做）

- **只新增本文件** `docs/PC实时镜像录制设计.md`。未修改任何源码、测试、前端、E18 固件、部署配置或既有文档；未 Git commit；未运行/改变任何服务；未连接真实板子/串口/香橙派；未烧录。 
- 未新增镜像实现、路由、配置、测试；**当前未实现**。`gateway/smartcar_debug/sample_stream.py`、`tests/test_sample_stream.py`、`docs/样本流协议原型.md` 是并行 `sample-stream` 子任务的产出，本文只把它们作为线格式/原型参考，不声称它们已接入 Edge/PC 镜像或 MCAP。 
- 未把本文加入 `docs/README.md` 文档地图/`HANDOFF.md`（本次只允许新增一份文档；实施/交接时再同步）。 
- 未修改 `history_sync.py`、`PC端历史同步设计.md`、`Codex-后端接入清单.md`、`后端-P1-接口说明.md`；本文的“未实现”边界与它们当前口径一致；实现后需要统一更新。 
- 未做真实基准/真机测试；§4 的 PC 合成基线来自 `_local/audit/perf-bench.md`，镜像带宽/延迟/CPU 是估算/目标。 

### 8.4 实施前检查清单（lead/实施者）

- [ ] 冻结 SCSF v1 字段/API（16B `var_key`、`generation`、`mcu_seq`、流 `seq`、frame_seq/cursor）；确认与 `sample_stream.py`/其文档/测试一致。 
- [ ] 确认 `Recorder.feed` 成功入队后 tap 的改动最小化，且异常/慢不改变 Edge 录制；确认 `MirrorHub` 不新增 demand、不改写线程/History/remote。 
- [ ] 确认路由仅 Edge 注册、默认关闭、`allowed_clients`/HTTPS/Bearer/Origin 语义；确认 `/latest`/`/workspace`/`/recording.state()`/`/events`/`/recordings` 不变。 
- [ ] 确认阶段 1 档位/限速/环默认值、锚点等待/fallback 策略、`min_free` 与 PC 目录。 
- [ ] 按 §6.4 建 `tests/test_mirror_*`（unittest/TestClient/临时目录/MockTransport；不依赖真机）；跑全量回归；性能/真机单独脚本与记录。 
- [ ] 准备香橙派/真实 E18 窗口（阶段 1 8ch×100Hz 60 s；阶段 2 32ch×1kHz 60 s + ≥10 min）；未做则标“待测”。 
- [ ] 实现后更新 P1/Codex/归档/文档地图/`HANDOFF` 的“已实现/未实现边界”；若新增 `health` 字段或 UI 端点，同步文档与测试。 
- [ ] 明确不把镜像当权威/归档/Edge 历史；对外文案按 §7.3；在实现完成前保持“当前未实现”。 

### 8.5 证据索引（写作时核对）

| 证据 | 位置/说明 |
| --- | --- |
| Edge 录制唯一入口 | `gateway/smartcar_debug/workbench.py` `Workbench.record()`（仅 `mode=="edge"`；当前工作树约 L539-561）；`recover`/remote 代理不改变。 |
| 样本入口与现有显示流 | `workbench.py` `Workbench.samples()`（约 L1387-1420）；`Workbench.collect()`（约 L1287 起）；`Client`/`overrun`（约 L176-196）。 |
| 权威录制/丢弃/队列 | `gateway/smartcar_debug/recording.py` `Recorder.feed()`（当前约 L318-334）、`Recorder._run()`、`_account_drops()`/`_flush_drops()`、`state()`（约 L298-310）；`Segment.sample()`（约 L142）。 |
| MCU 样本语义 | `protocol/agent-v2.txt`（`GROUP_SAMPLE`）；`serial_device.py` `_group_sample()`（组 seq/micros 共享、半区重复过滤）、`_configure_groups()`（generation 递增、组序号清空）、`samples()`。 |
| 现有 UDP 显示通道 | `gateway/smartcar_debug/remote.py` `SAMPLE=<16sIQd>`、`UDP_HEADER`、`UDP_LIMIT=1200`、`SAMPLES_PER_PACKET`、`EdgeStreams`、`RemoteTransport.datagram_received()`、`received=deque(maxlen=8192)`；`settings.py` `client_ttl=6.0`。 |
| 现有 UI WS | `app.py` `@app.websocket("/api/v1/events")`/`events()`（约 L831 起）；`Client` 队列/deque/`overrun`/1013。 |
| 鉴权与快照 | `app.py` `principal()`/`require_local()`/`require_edit()`（约 L128-154）；`health()`（约 L237-255）；`workspace()`/`latest()`（约 L576-589）；`download_recording()`（约 L782 起）。 |
| 历史/锚点/缺口推断 | `history.py` `History.start_session()`、`register_segment()`（锚点 `source_anchor_us`/`epoch_anchor_ms` 约 L1489-1494）、`_session_anchor()`（约 L2052-2074）、`query_samples()`（`time_ms` 约 L2426）、`_inferred_gaps()`（约 L2278-2302）、`read_mcap()`（约 L704-884）、`get_session()`（约 L1074-1083）。 |
| PC 归档原型 | `gateway/smartcar_debug/history_sync.py` 文件头/`HistorySync`；`docs/PC端历史同步设计.md` §0/§6/§7（第三轮加固：`include_samples` 默认 False、manifest SHA 基线、未做实时镜像）。 |
| 性能基线（PC 合成） | `_local/audit/perf-bench.md` §0/§3A/§3B/§4/§5（8ch×100Hz、32ch×1kHz 等；非板端）；`_local/bench/perf_bench.py`。 |
| SCSF 独立原型 | `gateway/smartcar_debug/sample_stream.py`（帧头/常量/`Sample`/`StreamEncoder`/`StreamDecoder`）；`tests/test_sample_stream.py`（并行子任务，75 tests）；`docs/样本流协议原型.md`（2026-12-16 落盘，独立协议原型）。**未接 app/Edge/MCAP。** |
| Codex 边界 | `docs/Codex-后端接入清单.md` §1.2（15 项 capabilities 不等于功能）、§3.2（录制只在 Edge）、§6（原生 PC 镜像录制/Host 本机录制未实现；`history_sync` 只是归档原型）。 |
| 验收基线 | `docs/V5-需求收敛-调试与数据管理.md` §5（32 路 1 kHz 60 s：60,000 组、无组序号缺口；LAN P95 ≤1 s）；`docs/E2E_Host_Edge.md` §6（不在脚本范围：长时间、断网、UDP 丢包等）。 |
| 依赖 | `pyproject.toml`（`fastapi`/`uvicorn[standard]`/`httpx` 等；`websockets` 随 uvicorn 安装，但 MVP 拉取不需要新增依赖）；`sample_stream.py` stdlib+zlib。 |

> 行号是 2026-12-16 04:0x 工作树快照；并行任务仍在修改 `recording.py`/`workbench.py`/`app.py`/`history_sync.py` 等，实施前请以**符号名**与当前文件为准。 

---

## 9. 一句话总结

**推荐：PC 主动通过 HTTPS 游标长轮询拉取 Edge 录制已接收的 `recorder.demand` 样本（独立 SCSF 帧），PC 写独立镜像 MCAP + 缺口/checkpoint；Edge 本地录制始终是唯一权威，镜像只读、可缺失、不新增 demand、不改 `/latest`/快照/既有 API。先做 8ch×100Hz 只读低速率 MVP（当前未实现），通过后再做 32ch×1kHz；Codex/UI 在实现并具备探测端点和本地状态前不得显示镜像开关。**
