# PC 历史同步 CLI（`tools/sync_history_to_pc.py`）

> **2026-12-16 方向调整**：PC 实时镜像录制**已取消 / 不实施**，不作为当前路线；PC 端当前路线改为**日志会话管理 + 归档 + Excel 导出**（新需求见 PC日志会话管理.md、[变量标注Excel导入导出.md](变量标注Excel导入导出.md)，由其他 Agent 落盘；未落盘/未集成前不要引用不存在的路由/命令）。本 CLI 是**已有的 PC 归档链路独立工具**，仍可用；未接 app/前端/Codex/MCP，未真机验收。Edge 侧保留/自动清理见 [保留与归档策略设计.md](保留与归档策略设计.md)。
>
> 状态：已实现并完成离线验证（fake `HistorySync` + 临时目录 + 本机回环 HTTP mock + **真实** `HistorySync`）。
> **未在真实 Edge / 香橙派 / E18 板卡上做实机归档验收**；真机首次使用请先 `--dry-run`。
>
> 配套：模块设计与 API 见 [PC端历史同步设计](PC端历史同步设计.md)；实现见
> [`gateway/smartcar_debug/history_sync.py`](../gateway/smartcar_debug/history_sync.py)；
> 回归见 [`tests/test_sync_cli.py`](../tests/test_sync_cli.py)。
> 本 CLI 是原型之后新增的独立工具层，**不接入** `app.py` / 工作台 / 前端 / Codex / MCP，也不改 E18、不提交 Git。

## 1. 定位

一条命令把 Edge 上的录制历史（会话元数据、MCAP 分段、事件快照；样本快照可选）**只读拉取**到 PC 归档目录：

```powershell
# 先只读演练：列出将下载 / 跳过的分段与快照，不建目录、不下载、不写报告
python tools/sync_history_to_pc.py `
  --edge https://192.168.10.152:8765 `
  --ca _local/pki/ca.crt `
  --token-file _local/pki/pc-host.token `
  --dest D:\SmartCarArchive `
  --dry-run

# 真正归档（默认：sessions 元数据 + MCAP + events；samples 关闭）
python tools/sync_history_to_pc.py `
  --edge https://192.168.10.152:8765 `
  --ca _local/pki/ca.crt `
  --token-file _local/pki/pc-host.token `
  --dest D:\SmartCarArchive

# 需要派生样本快照 / 本地归档复核时
python tools/sync_history_to_pc.py `
  --edge https://192.168.10.152:8765 `
  --ca _local/pki/ca.crt `
  --token-file _local/pki/pc-host.token `
  --dest D:\SmartCarArchive `
  --samples --verify
```

- 远端只发只读请求：`GET /api/v1/workspace`（仅解析 device_id 时）、`GET /api/v1/history/*`、`GET /api/v1/recordings/{filename}`。不启动/停止/改写录制，不向板卡或设备发命令。
- **不删除**任何本地归档；没有清理、保留、配额、自动修复或强制覆盖选项。详见 §9。
- token 只从文件读入，作为 `Authorization: Bearer …` 头发送；不打印、不写摘要/报告/manifest。
- stdout 只输出一份 UTF-8 JSON 摘要（成功、失败、参数错误都会输出）；进度/警告/错误写 stderr。
- 完整、逐分段的详细结果在 `<dest>/sync-report.json`；stdout 摘要是它的压缩视图，见 §7。

脚本需要 Python 3.11+，只依赖标准库和仓库内 `gateway/smartcar_debug/history_sync.py`（不需要启动网关、不需要 fastapi/httpx/pyserial）。

## 2. 必须先读：Edge 直连必要（Host 与 Edge 的差异）

**归档远端 Edge 必须直连 Edge；Host 只能归档 Host 本机的录制历史。** 原因：

| 能力 | Edge 直连（`--edge https://<Edge>:8765`） | Host（`--edge http://127.0.0.1:<port>` 等） |
| --- | --- | --- |
| `GET /api/v1/history/*`（sessions / segments / events / samples） | Edge 直接提供 | Host 可代理到其当前远端 Edge |
| `GET /api/v1/recordings/{filename}`（MCAP 下载） | Edge 直接提供 | **只读 Host 本机录制目录；不代理远端 Edge 的录制文件** |
| `device_id` | Edge `/api/v1/workspace` 返回的 id，通常 `serial-...` 或 `<edge_id>-mcu` | Host workspace 里的 `edge-...` 是 **Host 本地别名**；Host 内部可把它映射给 `/history/*`，但 `/recordings` 仍读本机 |
| 适用场景 | 归档远端 Edge 的完整历史 | 仅归档 Host 本机录制的历史（通常回环地址） |

由此带来的直接后果：

1. 若 `--edge` 填 Host，通常只能列出/下载 Host 本机 recorder 目录里的文件；远端 Edge 的 MCAP 缺失或返回 404。CLI 在分段失败时会附加 Host `/recordings` 提示，但这只是提示，不会自动改连 Edge。
2. **不要把 Host 的 `edge-...` 键当 Edge 的 `device_id`**。不传 `--device-id` 时，CLI 调用 `resolve_device_id()` 读取 **`--edge` 的 `/api/v1/workspace`** 来解析；`--edge` 指向 Edge 就得到 Edge 侧 id，指向 Host 就得到 Host 的 `edge-...` 别名。把 `edge-...` 直连 Edge 可能得到 **0 个会话**（不报错，`ok=true`、`counts.sessions.total=0`）。
3. 当解析到或显式传入的 `device_id` 以 `edge-` 开头时，CLI 会在 stderr 和摘要 `warnings` 中给出 Host/Edge 差异警告；`edge.notes` 始终包含直连说明。告警只是启发式，**不会阻断**（Edge 侧 id 理论上也可能以 `edge-` 开头）。
4. Host 本机录制（回环）归档可以连 Host；但若 Host 同时管理远端 Edge，仍不要用它归档远端 Edge。

`workspace` 有多台设备时：

- 不传 `--device-id` 会解析失败（exit 2，摘要列出候选 id），需要显式指定；
- 可用 `--device-id <Edge device_id>` 直接指定，或用 `--device-name <显示名/别名>` 让 `resolve_device_id(name=...)` 选择唯一匹配（两者互斥）。

TLS/鉴权边界（由 `HistorySync` 强制，CLI 不提供降级开关）：

- HTTPS 证书/主机名校验始终开启；`--ca` 提供私有 CA PEM，不传用系统信任库；**没有** `--insecure`/跳过校验选项。
- 明文 HTTP 仅允许回环主机；远程 Edge 必须 HTTPS。带 token 的回环 HTTP 默认也会被 `HistorySync` 拒绝（本 CLI 不暴露 `allow_insecure_http`，测试用 fake/无 token 回环）。
- 不跟随重定向、忽略环境 HTTP 代理，避免 token 被转发到其它主机。

## 3. 参数

| 参数 | 必填 | 默认 | 说明 |
| --- | --- | --- | --- |
| `--edge URL` | 是 | — | Edge 直连根地址，如 `https://192.168.10.152:8765`；不要带 `/api/v1`、查询或片段；**归档远端 Edge 时不要填 Host 地址** |
| `--ca PEM` | 否 | 系统信任库 | 验证 Edge 服务器证书的私有 CA（PEM 文件）；不传则用系统信任库；永远不跳过 TLS 校验 |
| `--token-file FILE` | 否 | 无 token | Edge 配对 token 文件（UTF-8，允许末尾换行/空白；空文件、多行/控制字符、>4096 字符拒绝）。内容不打印、不进摘要/报告/manifest；不提供命令行 token 参数，避免出现在 shell 历史/进程列表 |
| `--device-id ID` | 否 | 自动解析 | Edge 侧 `device_id`（**不是** Host 的 `edge-...` 别名）；不传则调用 `resolve_device_id()` 读 `/api/v1/workspace` |
| `--device-name NAME` | 否 | — | 仅用于解析 `device_id`：workspace 多设备时按显示名/别名选唯一一台；不能与 `--device-id` 同用 |
| `--dest DIR` | 是 | — | PC 归档根目录；写入 `<dest>/<device_id>/sessions/...` 和 `<dest>/sync-report.json`；`--dry-run` 不创建它 |
| `--sessions` | 否 | **始终开启** | **始终归档**会话元数据（`session.json` / `segments.json` / `manifest.json`）。保留该参数仅用于显式声明；当前 `HistorySync.sync()` 把会话元数据与分段归档绑定，无法关闭，因此**没有** `--no-sessions` 假开关 |
| `--recordings` | 否 | **始终开启** | **始终归档** MCAP 分段（`recordings/*.mcap`）。同上，仅显式声明；**没有** `--no-recordings` 假开关 |
| `--events` / `--no-events` | 否 | 开 | 归档 `events.jsonl` 快照（默认开）；事件很多时可用 `--no-events` 跳过，已存在的旧文件不会被删除 |
| `--samples` / `--no-samples` | 否 | **关** | 额外归档 `samples.jsonl` 派生样本快照；可能很大/较慢，**默认关闭**，显式 `--samples` 才开启 |
| `--verify` | 否 | 关 | 本地归档复核：同步前核对已有 manifest / SHA-256，不一致则中止（只报告、不删除/修复）；同步后再核本次产物。详见 §6 |
| `--dry-run` | 否 | 关 | 只读规划：列出将下载/跳过的分段、将归档/跳过的快照；不建目录、不下载、不写 report/manifest。详见 §5 |
| `--quiet` | 否 | 关 | 不显示 stderr 进度日志（警告/错误仍输出；stdout 摘要 JSON 不受影响） |
| `--version` | 否 | — | 打印工具/包版本后退出（退出码 0；此时 stdout 不是 JSON） |
| `-h` / `--help` | 否 | — | 帮助（含示例、退出码、Host/Edge 说明；退出码 0；stdout 不是 JSON） |

**不暴露/不支持的开关**（不会悄悄改变行为）：`--include-incomplete`、`--include-corrupt`、按 build/session/时间过滤、timeout/retries/backoff、`--allow-insecure-http`、`--token`、删除/清理/覆盖/修复开关。当前固定沿用 `HistorySync` 默认：`include_incomplete=False`、`include_corrupt=True`；需要更细控制时请直接用 `history_sync` 的 Python API（见设计文档）。

`--sessions` / `--recordings` 的定位：需求要求提供这两个参数；由于当前 API 不支持“只取元数据不下载”或“只下载不取元数据”，CLI 让它们**始终生效**并在帮助/摘要/文档中明确写明，而不是做成看起来能关、实际无效的开关。`--no-sessions` / `--no-recordings` 是未识别参数，会以 exit 2 拒绝。

## 4. 归档内容、目录布局与增量规则

### 4.1 目录布局

```
<dest>/
  sync-report.json                                  # 完整 SyncReport（每次真实 sync 原子替换；dry-run 不写）
  <device_id>/
    sessions/<session_id>/
      session.json                                  # 会话列表快照（始终归档）
      segments.json                                 # 分段列表快照（始终归档）
      manifest.json                                 # 本地权威归档状态（总是由 HistorySync 写入）
      events.jsonl                                  # 默认归档；--no-events 时不补写/不重写旧文件
      samples.jsonl                                 # 仅 --samples 时；默认不存在（若以前生成过则保留）
      recordings/<name>.mcap                        # 完成并校验后原子落位
      recordings/<name>.mcap.part                   # 下载中断/失败时可能残留的临时文件
```

- MCAP 是原始历史；`samples.jsonl` 只是便于离线查询/画图的派生快照，默认不拉取（避免大 JSONL）。这也是默认设置 `include_samples=False` 的原因。
- 归档根下按 `device_id` 隔离；同一个 `dest` 可放多台设备，但请勿并发写同一目录（无文件锁，见 §9）。
- 已有文件不会被 CLI 主动删除；关闭 `--samples` 不会删除旧的 `samples.jsonl`。

### 4.2 当前增量/跳过规则（CLI 与 `HistorySync` 一致）

`HistorySync.sync()` 是实际归档执行者；CLI 的 `--dry-run` 只读复刻以下规则。

**MCAP 分段**（`<session>/recordings/<name>.mcap`）：

- 仅当本地目标存在且是普通文件（非符号链接/目录）、大小匹配清单（当服务端给出 `size_bytes`/`size`）、并且至少有一个**摘要基准**时才可能跳过：
  - 服务端在分段条目里给出的摘要（`sha256`/`md5`/`hashes`/`hash` 等；当前 Edge 实际不返回）；
  - 或本地 `manifest.json` 中该分段记录的 SHA-256（首次成功归档时写入的基线）。
- 所有可用的服务端摘要必须匹配；若 manifest 有 SHA-256，本地 SHA-256 也必须匹配。
- **没有任何摘要基准时不会“仅按大小跳过”**：既有文件也会重新下载（重新建立基线/校验）。
- 本地被同长度篡改（SHA-256 与 manifest 不同）→ 重新下载。重新下载成功后原子替换本地文件：
  - 远端内容与旧 manifest 基线一致 → 成功，`manifest_hash_verified=true`、`hash_source="manifest"`（本地修复）；
  - 远端内容也与旧 manifest 不一致（例如服务端分段被重写/替换）→ 该分段失败（`HistorySyncIntegrityError`），保留旧文件、不提升新文件，`report.ok=false` → exit 3。CLI 不删除旧文件，也没有强制覆盖选项。
- 服务端提供摘要且匹配：`hash_verified=true`、`hash_source="server"`。仅本地 manifest 基线匹配：`hash_verified=false`、`manifest_hash_verified=true`、`hash_source="manifest"`。全新下载且无任何摘要基准：`hash_source="none"`、`hash_verified=false`、`manifest_hash_verified=false`。
- CLI 默认不归档 `.mcap.incomplete`（`include_incomplete=False`），所以列出的分段默认都是完成段；`--dry-run` 仍按“不完整段不能用旧 manifest 基线跳过、只认服务端摘要”的规则处理理论上的 `.incomplete` 条目。
- 每次真实同步都会为所有会话重新列出分段（发现新分段/补全段），已存在的合格段记为 `skipped`，不重新下载。

**events / samples 快照**：

- 仅当以下条件**全部**满足才跳过重新导出（`status="skipped"`，`hash_source="manifest"`）：
  1. 会话稳定：`stopped_at` 非空、`active` 为假、`unfinished` 为假；
  2. manifest 的 `session_id` / `device_id` 与当前一致，且 `session_updated_at` 等于会话 `updated_at`（`updated_at` 不能缺失）；
  3. manifest 中该快照 `complete=true`，且带有效 SHA-256；
  4. 本地 `events.jsonl` / `samples.jsonl` 存在，且其 SHA-256 与 manifest 记录一致。
- 任一不满足（包括本地快照被篡改、manifest 缺摘要）→ 重新导出（先写临时文件、算 SHA-256、原子替换）。`--no-events` / 未开 `--samples` 时对应 `action="disabled"`，不会请求该资源，也不会改旧文件。
- 快照是分页 GET 的近似时间点结果；活动会话不保证事务一致，也不保证包含所有并发新增样本/事件。它是派生副本，**不能替代 Edge 上的原始 MCAP**。

`manifest.json` 与 `sync-report.json` 由 `HistorySync` 写入，CLI 只读它们（`--verify`）并把关键字段复制进摘要。`manifest.complete` / `SyncReport.ok` 只表示**流程完成**，不是服务端证明（见 §8）。

## 5. `--dry-run`：只读规划

`--dry-run` 只做：

1. 若未传 `--device-id`：`GET /api/v1/workspace` → `resolve_device_id()`；
2. `GET /api/v1/history/sessions`（分页）；
3. 对每个会话 `GET /api/v1/history/segments`（分页，`include_incomplete=false&include_corrupt=true&verify=auto`）；
4. 读取 `<dest>/<device_id>/sessions/*/manifest.json`，并按 §4.2 规则读取/哈希**已存在**的本地 MCAP（仅在需要判断跳过时）。

它**不会**：

- 创建 `<dest>`、任何会话目录、`sync-report.json`、`manifest.json`、`.part` 或 MCAP；
- 请求 `/api/v1/recordings/*`、`/api/v1/history/events`、`/api/v1/history/samples`（因此无法预知事件/样本条目数量，只给出快照“将归档/将跳过”的动作）；
- 调用 `HistorySync.sync()`，不写任何文件。

摘要里的规划结果：

```json
{
  "mode": "dry-run",
  "ok": true,
  "report_path": null,
  "report_written": false,
  "plan": {
    "ok": true,
    "would_download": [
      {"session_id": "…", "name": "…-0000.mcap", "path": "D:\\…\\recordings\\…-0000.mcap",
       "size_bytes": 607, "reason": "本地不存在"}
    ],
    "would_skip": [
      {"session_id": "…", "name": "…-0001.mcap", "path": "D:\\…",
       "size_bytes": 207, "hash_source": "manifest", "reason": "本地大小与摘要均通过（manifest SHA-256）"}
    ],
    "sessions": [
      {
        "session_id": "…", "session_status": "completed", "stable": true,
        "action": "archive", "directory": "D:\\…\\sessions\\…",
        "segments": [{"name": "…", "path": "…", "action": "download|skip|failed",
                      "size_bytes": 607, "local_size": null, "hash_source": null,
                      "reason": "…"}],
        "events": {"action": "archive|skip|disabled", "path": "…", "reason": "…"},
        "samples": {"action": "archive|skip|disabled", "path": "…", "reason": "…"}
      }
    ],
    "counts": {
      "sessions": {"total": 1, "planned": 1, "failed": 0},
      "segments": {"total": 2, "would_download": 1, "would_skip": 1,
                   "invalid": 0, "bytes_to_download": 607},
      "events": {"would_archive": 0, "would_skip": 1},
      "samples": {"would_archive": 0, "would_skip": 0}
    },
    "errors": [],
    "notes": ["…"]
  }
}
```

- `plan.counts` 同时是顶层 `counts`；`plan.sessions` 同时是顶层 `sessions`。
- `plan.would_download` / `plan.would_skip` 是**分段**的扁平列表；快照动作在 `plan.sessions[].events/.samples` 和 `counts.events/.samples`。
- 计划是**只读快照**：实际运行时数据可能变化；`would_download` 的分段可能因远端与旧 manifest 不一致而失败；`would_skip` 依赖的本地文件也可能在运行前被改动。真实结果以 `sync` 摘要 + `sync-report.json` 为准。
- 规划期间发现单会话 `session_id` 非法/分段条目非法/分段列表失败 → 该会话/分段记为 `failed`，其他继续，`plan.ok=false`，退出码 **3**；会话列表本身失败（401/TLS/不可达等）→ 退出码 **1**。
- `--dry-run --samples` 只把 samples 快照标为待归档（不请求 samples）；`--dry-run --no-events` 标为 disabled。

## 6. `--verify`：本地归档复核（只报告，不删除/不修复）

`--verify` 是显式的本地审计，分为两段。它**不是**与 Edge 的联网比对，也不调用远端校验。

### 6.1 同步前：`verification.before`

对 `<dest>/<device_id>/sessions/*/manifest.json` **全部**清单做只读检查（包括 Edge 当前列表里已不存在的旧会话）：

- manifest 是否可读/是合法对象；`device_id` / `session_id` 是否与位置一致；manifest 文件本身不跟随符号链接。
- `manifest.segments[]`：名称安全（`safe_segment_filename`，拒绝路径穿越/Windows 保留名等）；文件存在、非符号链接/目录；大小与 manifest `size` 一致；SHA-256 与 manifest `sha256` 一致；manifest 缺有效 SHA-256 记为无法核对。
- `manifest.events` / `manifest.samples`（`complete=true` 的记录）：文件存在、正则/普通文件、SHA-256 一致、JSONL 行数与 `count` 一致。
- 任何问题都会写入 `issues`（`kind` 等字段，最多 50 条；`total_issues`/`issues_truncated` 给出实际数量），`before.ok=false`。

**发现任何问题时：不执行同步、不发 history/recordings 请求、不改写任何文件**——包括损坏的 MCAP、`.part`、旧 `manifest.json`、旧 `sync-report.json` 都不会被删除/修复/覆盖；`report_path=null`、`report_written=false`、`verification.after=null`，退出码 **3**。若未显式传 `--device-id`，在 verify 之前仍会先 `GET /workspace` 解析设备；失败后不会再发其它请求。

常见 `kind`：`manifest_invalid`、`manifest_session_mismatch`、`manifest_device_mismatch`、`manifest_entry_invalid`、`unsafe_segment_name`、`not_regular_file`、`missing`、`unreadable`、`size_mismatch`、`manifest_digest_missing`、`sha256_mismatch`、`unsafe_snapshot_name`、`count_mismatch`、`archive_unreadable`。

### 6.2 同步后：`verification.after`

同步完成且写报告后，对本次 `report` 中所有 `downloaded`/`skipped` 分段与 `archived`/`skipped` 快照重新读取并复核：

- 分段：路径在会话目录内、存在、普通文件、大小与报告一致、SHA-256 与报告 `sha256` 一致；`failed` 分段不参与复核（由 `report.ok`/`errors` 表达）。
- 快照：`events.jsonl` / `samples.jsonl` 存在、非符号链接/目录、SHA-256 与报告一致、JSONL 行数与报告 `count` 一致。

不一致时：`after.ok=false`、退出码 **3**、`error.type="verification_failed"`、`phase="verify_after"`；**不删除、不修复、不重新下载**，原文件保留。`sync-report.json` 已写出，可用 `errors`/`verification.after.issues` 排查。

### 6.3 与 `--dry-run` 组合

`--dry-run --verify`：只做 `verification.before`（只读），仍输出 `plan`；`before` 不一致时退出码 **3** 且 `error.type="verification_failed"`、`phase="verify_before"`；不写任何东西。`before` 通过时按 dry-run 正常退出（0 或规划失败的 3）。

### 6.4 不一致怎么办

CLI **不会**替你删除或修复。建议：

1. 停止其它可能写入该归档目录的进程/同步任务（无文件锁，避免并发）。
2. 查看 `verification.before.issues` / `.after.issues` 的 `kind`、`path`、`expected`、`actual`。
3. 若是本地 MCAP 损坏而远端仍与 manifest 基线一致：可先人工把损坏文件移走/改名（自行保留证据），再**不带 `--verify`** 运行同步；当前 `HistorySync` 会重新下载并校验后原子替换。
4. 若远端内容已变化、与旧 manifest 不一致：重新下载会令该分段失败（exit 3）。此时需要人工判断保留旧归档还是换用新归档（例如换个 `--dest` 重新归档）；CLI 没有 `--force`/`--overwrite`/删除选项。
5. 旧 manifest 缺少 SHA-256/损坏导致无法核对时：同样需要人工确认后处理；不要直接删数据。

`--verify` 只是额外审计，不替代 §8 的校验限制，也不替代备份。

## 7. 输出摘要 JSON

- **stdout**：只有一个 JSON 文档（UTF-8、2 空格缩进、末尾换行）。
  - 真实 `sync`、`--dry-run`、`--verify`、`--quiet` 都会输出；失败、未捕获异常、Ctrl-C 也会输出。
  - 参数解析失败（exit 2）输出最小但结构一致的摘要（`options: {}`、各数据字段 `null`/空列表，`error.type="arguments"`）。
  - `--help` / `--version` 例外：它们按常规打印帮助/版本并以 0 退出，stdout 不是 JSON。
- **stderr**：`警告：…`、`错误：…` 与 `HistorySync` 的进度日志（默认 INFO；`--quiet` 仅保留 WARNING+；警告/错误始终输出）；所有 stderr 文本也经过 token 脱敏。
- token 值不会出现在摘要、stderr、`sync-report.json`、`manifest.json` 中；`auth` 只暴露 `mode` / `token_present` / `token_file`（文件路径）。
- `sync-report.json` 是完整报告（`SyncReport.to_dict()`，含全部会话/分段/错误/`integrity`）；stdout 摘要的 `sessions` 是压缩视图，不含逐分段条目，避免摘要过大。逐分段细节请看报告。

### 7.1 真实 `sync` 摘要字段

| 字段 | 说明 |
| --- | --- |
| `schema` / `tool` / `version` | 摘要 schema（当前 1）、工具名、`smartcar_debug` 版本 |
| `ok` | `exit_code == 0`；**不是**服务端校验证明（见 §8） |
| `mode` | `"sync"` 或 `"dry-run"` |
| `exit_code` | 本次退出码（语义见 §8 前的表：0/1/2/3/130） |
| `started_at` / `finished_at` / `elapsed_ms` | UTC 起始/结束时间与耗时 |
| `edge` | `url`、`device_id`、`device_id_source`（`explicit`/`resolved`）、`device_name`、`direct_required: true`、`notes`（始终含 Host `/recordings` 不代理远端说明） |
| `destination` / `archive_root` | 解析后的归档根与 `<dest>/<device_id>` |
| `options` | `sessions`/`recordings` 始终 true；`events`、`samples`、`verify`、`dry_run`、`quiet` 为实际取值 |
| `auth` | `mode`（`none`/`token-file`）、`token_present`、`token_file`（路径，不是内容） |
| `report_path` / `report_written` | 本次真实写入 `<dest>/sync-report.json` 时的路径与 `true`；`--dry-run` 或 verify 提前中止时为 `null`/`false`（旧报告文件不会因此被改动） |
| `report_ok` | `SyncReport.ok`；`--dry-run` 或未写报告时为 `null` |
| `counts` | 同步：`SyncReport.counts()`（`sessions`、`segments{downloaded,skipped,failed,bytes_downloaded}`、`events`/`samples` 各 `{sessions_archived,sessions_skipped,sessions_failed,items}`）；dry-run：规划计数（见 §5） |
| `integrity` | 同步：`SyncReport.integrity`（`segments`、`server_hash_verified`、`manifest_hash_verified`、`unverified_segments`、`skipped_without_digest`、`failed_segments`、`all_server_hash_verified`、`all_digest_verified`）；dry-run/未同步：`null` |
| `sessions` | 同步：压缩会话列表 `{session_id,status,directory,segments{downloaded,skipped,failed},events,samples,errors}`；dry-run：`plan.sessions`（规划明细） |
| `errors` | 同步：`SyncReport.errors`（逐项，已脱敏；`scope/session_id/segment/type/message/attempts` 等）；dry-run：规划错误；fatal 失败见 `error` |
| `warnings` | 不阻断运行的提示：未提供 `--token-file`、启用 `--samples`、`edge-...` device_id、明文 HTTP、分段失败时的 Host 提示等 |
| `plan` | 仅 dry-run 为对象，否则 `null` |
| `verification` | 仅 `--verify` 为对象 `{enabled,ok,before,after,note}`，否则 `null`；`before` 见 §6.1，`after` 见 §6.2 |
| `error` | 非零退出时的结构化原因 `{type, phase, message}`；成功为 `null`。`type` 可为异常类名或 `arguments`/`plan_incomplete`/`report_incomplete`/`verification_failed`/`KeyboardInterrupt`；`phase` 为 `arguments`/`resolve`/`setup`/`plan`/`verify_before`/`sync`/`verify_after` |

真实同步摘要（节选；**记录于 0.4.3 时期**，其中 `version` 是历史样例值；当前 1.0.0 运行时会输出 `"version": "1.0.0"`，其余 `schema`/字段以实际输出为准；路径/URL 已简化，实际还会包含完整 `edge`/`options`/`auth`/`warnings` 等字段）：

```json
{
  "schema": 1, "tool": "sync_history_to_pc", "version": "0.4.3",
  "ok": true, "mode": "sync", "exit_code": 0,
  "edge": {"url": "https://192.168.10.152:8765", "device_id": "car-01-mcu",
           "device_id_source": "resolved", "direct_required": true,
           "notes": ["完整归档必须直连 Edge：…"]},
  "destination": "D:\\SmartCarArchive",
  "archive_root": "D:\\SmartCarArchive\\car-01-mcu",
  "options": {"sessions": true, "recordings": true, "events": true,
              "samples": false, "verify": false, "dry_run": false, "quiet": false},
  "auth": {"mode": "token-file", "token_present": true, "token_file": "D:\\keys\\pc-host.token"},
  "report_path": "D:\\SmartCarArchive\\sync-report.json",
  "report_written": true, "report_ok": true,
  "counts": {
    "sessions": {"total": 2, "complete": 2, "partial": 0, "failed": 0},
    "segments": {"downloaded": 2, "skipped": 5, "failed": 0, "bytes_downloaded": 4200000},
    "events": {"sessions_archived": 0, "sessions_skipped": 2, "sessions_failed": 0, "items": 87},
    "samples": {"sessions_archived": 0, "sessions_skipped": 0, "sessions_failed": 0, "items": 0}
  },
  "integrity": {
    "segments": 7, "server_hash_verified": 0, "manifest_hash_verified": 5,
    "unverified_segments": 2, "skipped_without_digest": 0, "failed_segments": 0,
    "all_server_hash_verified": false, "all_digest_verified": false
  },
  "sessions": [
    {"session_id": "…", "status": "complete", "directory": "D:\\…\\sessions\\…",
     "segments": {"downloaded": 2, "skipped": 5, "failed": 0},
     "events": {"status": "skipped", "count": 87, "total": 87,
                "hash_source": "manifest", "hash_verified": false, "manifest_hash_verified": true},
     "samples": null, "errors": 0}
  ],
  "errors": [], "warnings": [],
  "plan": null, "verification": null, "error": null
}
```

说明：上面示例里 2 个新下载段 `hash_source="none"`（`unverified_segments=2`），5 个复用段 `hash_source="manifest"`（`manifest_hash_verified=5`）；所以 `all_digest_verified=false`，而 `all_server_hash_verified=false` 才是当前 Edge 的常态。

失败摘要示例（`--verify` 命中损坏的本地分段；完整字段见 §6/§7.1）：

```json
{
  "ok": false, "mode": "sync", "exit_code": 3,
  "report_path": null, "report_written": false, "report_ok": null,
  "counts": null, "integrity": null, "sessions": [], "errors": [],
  "verification": {
    "enabled": true, "ok": false,
    "before": {
      "ok": false, "scope": "existing-archive", "manifests": 1,
      "segments_checked": 2, "snapshots_checked": 1,
      "total_issues": 1, "issues_truncated": false,
      "issues": [{
        "kind": "sha256_mismatch", "session_id": "…", "name": "…-0000.mcap",
        "path": "D:\\SmartCarArchive\\…\\recordings\\…-0000.mcap",
        "expected": "<manifest 中的 64 位 sha256>", "actual": "<重算的 64 位 sha256>",
        "message": "本地分段 SHA-256 与 manifest 不一致"
      }]
    },
    "after": null,
    "note": "校验只针对本地归档：…"
  },
  "error": {
    "type": "verification_failed", "phase": "verify_before",
    "message": "本地归档校验发现 1 处不一致，未执行同步（不删除、不修复任何文件）；详见 verification.before.issues"
  }
}
```

## 8. 退出码

| 退出码 | 含义 | 典型情形 |
| --- | --- | --- |
| `0` | 成功 | 同步完成且 `report.ok=true`（若 `--verify`，`before`/`after` 都通过）；或 dry-run 规划完成无错误（若 `--verify`，`before` 通过） |
| `1` | 运行/网络/归档异常 | `resolve_device_id` 的 401/TLS/不可达/协议错误；会话列表失败；`sync()` 抛出（鉴权/TLS/网络/写报告失败等）；未预期异常 |
| `2` | 参数或配置错误 | 缺 `--edge`/`--dest`、未知参数（含 `--no-sessions` / `--no-recordings`）、token 文件缺失/为空/多行、URL/CA/device_id/destination 校验失败、远程明文 HTTP 带 token、workspace 无设备/多设备无法唯一解析、`--device-id` 与 `--device-name` 同用 |
| `3` | 报告不完整或本地校验不一致 | `SyncReport.ok=false`（任一分段/快照失败，部分归档已落盘）；`--verify` 的 `before`/`after` 不一致（**仅报告，不删/不修**）；dry-run 规划发现错误（非法 session/segment、单会话分段列表失败）；可同时发生 |
| `130` | 用户中断（Ctrl-C） | `KeyboardInterrupt`：可能留下 `.part`/未写完的报告；CLI 不删除任何归档；重跑即可增量续传（当前 Edge 不支持 Range 时分段从头重下） |

- 参数/配置错误（2）在发出任何历史/录制请求前结束：参数语义与 token 文件在解析阶段校验；URL/CA/destination/device_id 在 `HistorySync` 构造器中校验；workspace 多设备/无设备歧义则需要先读一次 `/api/v1/workspace`（不读 history/recordings）。
- `3` 是有意的“部分成功”：不要把它当全量成功；查看 `error`、`errors`、`report_ok`、`verification` 和 `sync-report.json`。脚本/Codex 应以 `exit_code`/`ok` 判定，并检查 `counts`/`integrity`。
- `1` 是“无法完成/无法给出可靠报告”；`report_path=null`、`report_written=false`（若 `sync()` 已写报告后 CLI 在 post-verify 前异常，则以磁盘实际文件为准）。

## 9. 摘要/校验限制（务必读）

1. **当前 Edge 不提供服务端摘要**：`History` 分段条目与 `/recordings/{filename}` 响应都没有 hash 字段，因此全新下载的分段一定是 `hash_verified=false`、`hash_source="none"`、`manifest_hash_verified=false`，并计入 `unverified_segments`；`all_server_hash_verified=false`。首次归档后的 `sync-report.json` 摘要里 `unverified_segments>0`、`all_digest_verified=false` 是**正常**的，不代表下载失败。
2. **`manifest_hash_verified`/`hash_source="manifest"` 只是本地基线**：第二次运行按 manifest 记录的 SHA-256 校验并跳过，`all_digest_verified` 可能为 `true`，但这只证明“本次看到的字节与上一次 PC 自己记下的基线一致”，**不是** Edge 的服务端证明，也不防“首次归档时就已损坏/被替换”的情况（首次无服务端摘要可比）。服务端以后若返回摘要，`hash_source="server"`、`hash_verified=true` 才表示服务端摘要匹配。
3. **`ok` / `report_ok` / `manifest.complete` 只表示流程完成**：它们不是服务端 attestation；**不要仅凭这些字段删除 Edge/板卡上的原始录制或上游数据**。同理 `all_digest_verified=true` 也只相对本地基线成立。
4. **事件/样本没有服务端摘要**：`events.jsonl` / `samples.jsonl` 的 SHA-256/行数只是本地记录（`hash_verified=false`），不做“与服务端 hash 比对”；快照是分页查询的近似时间点，活动会话不保证事务一致/无遗漏。样本快照默认不归档，MCAP 仍是原始权威。
5. **`--verify` 只检查本地**：它不比较 Edge 上的内容，无法发现“远端实际缺失/错误但本地自洽”的情况；例如 `device_id` 填错导致 0 个会话时，摘要可能是 `ok=true`、`total_issues=0`——请看 `counts.sessions.total`、Host/Edge 警告和 `device_id_source`。它也不解析 MCAP 语义、不校验记录完整性/时间范围/变量质量，只核对文件存在、类型、大小、SHA-256、JSONL 行数。
6. **`--verify` 的范围有限**：只覆盖 `<dest>/<device_id>/sessions/*/manifest.json` 引用的文件（同步前）和本次报告中的成功条目（同步后）；不检查不在 manifest 中的孤立文件、`.part`、临时文件、以及其它 `device_id` 或其它 `dest` 的归档。manifest 缺失/损坏/无摘要会被记为 issue 并中止，不会自动重建。
7. **没有文件锁/并发保护**：CLI 与 `HistorySync` 都不加进程锁。不要同时跑多个同步/校验/手工改写同一归档目录；`--verify` 的“检查—同步—再检查”之间文件仍可能被其它进程改变。建议把 `--verify` 当审计，而不是强一致事务。
8. **摘要是压缩视图，不是全部证据**：真实 `sync` 的 stdout 摘要不含逐分段条目（`--dry-run` 的 `plan` 会列每段动作，但不含同步后的结果）；完整 `errors`/逐段结果/`integrity` 在 `sync-report.json`。失败时以报告与 `verification` 为准；`sync-report.json` 每次真实 sync 原子替换，旧报告不保留历史版本。
9. **不做配额/磁盘空间预检；不做去重/压缩/加密**：可用空间不足时可能在下到一半时报错（`HistorySync` 会保留 `.part`），CLI 只返回非零退出码；同一段多份/多设备不做跨设备合并去重。归档不是备份方案（同盘损坏/误删无保护），重要数据请另行备份并验证。
10. **没有与真实 Edge 的实机验收**：见 §11；本 CLI 的“已验证”范围是离线 fake + 回环 mock + 真实 `HistorySync` 代码路径。

## 10. 未接自动清理与其它边界

- **与 Edge 保留/自动清理的关系（2026-12-16 更新）**：Edge 侧保留规划器与自动清理服务（`retention.py` / `retention_service.py`，默认启用，`archive_required=false` 时允许整会话删除最旧 completed 会话，存在数据丢失风险）已实现，详见 [保留与归档策略设计.md](保留与归档策略设计.md)；但它与本节 CLI/PC 归档仍未接线，本 CLI 不触发、不感知 Edge 清理，也不回传归档确认。PC 实时镜像录制已取消/不实施，PC 端当前路线为日志会话管理 + 归档 + Excel 导出（新需求见 PC日志会话管理.md、[变量标注Excel导入导出.md](变量标注Excel导入导出.md)，待落盘/待集成）。
- **未接自动清理/保留策略/配额到本 CLI**：不自动删除旧会话/旧分段、不按容量或天数淘汰、不做 GC、不清理 `.part`、不清理旧 manifest/旧报告、不压缩、不自动修复损坏文件。需要清理归档副本请由用户/上层策略显式处理（本工具不提供删除命令）。
- 本 CLI **自身不删除任何文件**。`HistorySync` 内部按其设计可能在下载失败/完整性失败重试时删除自己刚写的临时 `.part`，并按增量规则原子替换 `manifest.json`/`sync-report.json`；这不是 CLI 的清理动作，也不会删除既有归档分段/旧会话。`--verify` 不修复不删除。
- 不启动/停止录制，不改 Edge 数据、不改 `history.py`/`recording.py`/`app.py`/`workbench.py`/前端/E18。
- 不接入 `app.py`、工作台、VS Code、MCP、Codex；没有 Hook/通知；没有定时任务/后台服务；没有配置文件/环境变量；所有参数走命令行。
- 不提供 `--include-incomplete` / `--include-corrupt` / 时间范围 / build / session 过滤 / 并发下载 / 断点续传控制（沿用 `HistorySync` 默认与当前 Edge 能力：无 Range 时重试从头下载）。
- 不做端到端加密/访问控制/权限管理；token 文件权限、归档目录权限由用户/OS 负责。
- 不检查归档文件是否被其它程序占用/只读；遇到 OSError 会以退出码 1/3 报告。
- Host 的 `/recordings` 代理问题不在本 CLI 修复；Host 侧改造属于其它工作项。本 CLI 只是明确提示并支持直连 Edge。

## 11. 测试与验证

```powershell
# 本 CLI 回归（69 项）
python -m unittest tests.test_sync_cli -v

# 与 HistorySync 原回归一起跑（本次工作树 unittest 输出：Ran 112 tests, OK (skipped=2)）
python -m unittest tests.test_history_sync tests.test_sync_cli
```

`tests/test_sync_cli.py` 覆盖（不连真板、不连真实 Edge、不占串口、不启动 Host）：

- 参数校验/退出码 2：缺参、未知参数（含 `--no-recordings`/`--no-sessions` 假开关）、空/多行/缺失 token 文件、坏 URL/CA/device_id/destination、远程明文 HTTP 带 token、`--device-id`/`--device-name` 互斥、`--help`/`--version`。
- 设备解析：`resolve_device_id()` 调用与参数、显式 `--device-id` 不解析、解析配置错误 exit 2、解析 HTTP 错误 exit 1、`edge-...` 警告、Host 说明、多设备 exit 2。
- token 脱敏：成功/失败摘要与 stderr 不含 token；异常/`report.errors` 中回显 token 被替换；带引号 token 的 JSON 转义形式被替换；极短 token（如 `true`）不会破坏 JSON；未知 `Bearer` 凭据被脱敏但不误伤中文说明；token 文件路径保留。
- dry-run：不建目录/不写 report/manifest/不下载/不调 `sync()`；全新归档全部 `would_download`；完整归档列出 `would_skip`；同长度篡改、manifest 缺摘要、manifest 缺失 → `would_download`（绝不按大小假跳过）；服务端摘要锚点；events 跳过需稳定会话 + `updated_at` + 完整 manifest + hash 匹配；`--samples`/`--no-events`；单会话分段失败 exit 3；会话列表失败 exit 1；非法 session/segment 名称 fail-closed。
- 同步流程：默认 `include_samples=False`/`include_events=True` 传给 `HistorySync` 与 `sync()`；`--samples`/`--no-events`/`--ca` 透传；部分失败 `report.ok=false` → exit 3 且保留摘要/错误/Host 提示；同步异常 exit 1；`/recordings` 失败提示；`KeyboardInterrupt` exit 130；未预期异常仍输出合法 JSON。
- `--verify`：干净归档 before/after 通过；篡改/缺失/大小/摘要/快照 hash/行数/非法 manifest/路径穿越/manifest 设备不匹配等 issue；issue 截断与 `total_issues`；verify 失败时**不调用 sync、不发 history/recordings 请求、不改任何文件（含 `.part`、旧报告、损坏文件）**；post-verify 不一致 exit 3 且不修复不删除；dry-run + verify；`verify` 无归档目录通过。
- **回环集成**：`http.server` 复刻只读 Edge 路由 + **真实 `HistorySync`** + 临时归档：首次同步（`hash_source=none`、`unverified_segments=2`）、二次同步（全 skip、`manifest_hash_verified=2`、`all_digest_verified=true`、`all_server_hash_verified=false`、无 `/recordings` 请求）、真实 `--verify` 通过、同长度篡改后 dry-run 报 `would_download` 且真实同步重下修复、`--verify` 篡改中止且（显式 `--device-id` 时）零网络请求、默认不请求 `/history/samples`、`--samples --no-events` 生效、多设备解析 exit 2、Host `edge-...` 陷阱 0 会话 + 警告。

**未验证/边界**：未连接真实 E18、香橙派或真实 Edge 服务；未验证真实 TLS 私签 CA/配对 token 的端到端归档（`tests/test_history_sync.py` 另有本地 openssl TLS + 真实 `app.py` 契约测试，但本 CLI 的集成测试走无 token 回环 HTTP）；未做 10 分钟/大文件/低磁盘/并发写/Windows 符号链接的真实演练。真机首次使用请先 `--dry-run`，再小范围真实同步并核对 `sync-report.json`。

相关回归：[`tests/test_history_sync.py`](../tests/test_history_sync.py)（`HistorySync` 模块，含 TLS/真实 app 契约等，由 history-sync 工作项维护）、[`docs/PC端历史同步设计.md`](PC端历史同步设计.md)（模块 API 与边界；该文档为原型阶段设计，其中“未增加 CLI”是当时口径，CLI 作为独立工具层后加，不改变 app/前端/MCP 未接线的边界）。

## 12. 常见问题与排查

| 现象 | 排查 |
| --- | --- |
| `exit 2`，`error.type="arguments"` | 看 stderr 的 usage/错误；确认必填 `--edge`/`--dest`；不要用 `--no-sessions`/`--no-recordings`；`--device-id` 与 `--device-name` 不要同用 |
| `exit 2`，`HistorySyncConfigError`（resolve/setup） | 检查 `--edge` 是否只到端口、是否 HTTPS（远程）；`--ca` 是否存在；`--dest` 是否是目录；`--device-id` 是否安全；workspace 多设备时用 `--device-id` 或 `--device-name` |
| `exit 1`，HTTP 401/403 | token 文件是否正确/是否过期/是否对应这台 Edge；确认 `--edge` 指向签发该 token 的 Edge；不要用 Host 的 token 去连 Edge 除非配对就是如此 |
| `exit 1`，TLS 证书校验失败 | 用 `--ca` 指向签发 Edge 证书的私有 CA PEM；确认证书 SAN 含访问的 IP/主机名；CLI 不跳过校验 |
| `sessions.total=0` 但 `exit 0` | 可能 `device_id`/Edge 不对：常见是把 Host 的 `edge-...` 用于直连 Edge，或 `--edge` 指向 Host 但远端记录不在 Host 本机。看 `warnings` 与 `edge.notes`，在 Edge 的 `/api/v1/workspace` 确认 device_id |
| 分段 404 / 提示 Host `/recordings` | `--edge` 很可能指向了 Host；改填 Edge 地址直连；Host 只归档其本机录制 |
| `exit 3`，`report_incomplete` | 看 `errors` 与 `sync-report.json`：某分段/快照失败（摘要不一致、404、写入失败等）；修复原因后重跑（增量跳过已成功的段）；不会删除已有归档 |
| `exit 3`，`verification_failed` | 按 §6.4 处理：先停写、看 issues、人工决定；CLI 不删/不修/不覆盖。`before` 失败时本次 sync 未运行 |
| `hash_verified=false`、`all_digest_verified=false` | 当前 Edge 不提供摘要时的正常结果，见 §9；看 `hash_source`/`manifest_hash_verified`/`unverified_segments` 判断依据 |
| 下载中断/`Ctrl-C`（130）/有 `.part` | 重跑即可继续；当前 Edge 无 Range，分段会从头下载；`.part` 在失败重试时由 `HistorySync` 处理，CLI 不清理；确认空间/网络 |
| 磁盘占用/想清理旧归档 | 本 CLI 不做清理（§10）；请人工/上层保留策略处理；不要用本工具当自动 GC |
| `--samples` 很慢/很大 | 默认关闭是有意的；确认确实需要 `samples.jsonl` 再开；事件也很多时用 `--no-events`；MCAP 已含原始数据 |
| 摘要和 `sync-report.json` 数字对不上 | `counts` 在两者中应一致；`sessions` 在摘要中是压缩视图；`report_path` 指向本次报告；verify 提前中止时 `report_path=null`，磁盘上旧报告未改动 |

## 13. 相关文件

- [`tools/sync_history_to_pc.py`](../tools/sync_history_to_pc.py)：CLI 入口、参数、规划/校验/摘要逻辑（只依赖标准库 + `history_sync`）。
- [`tests/test_sync_cli.py`](../tests/test_sync_cli.py)：69 项回归（fake + 临时目录 + 回环 mock + 真实 `HistorySync`）。
- [`gateway/smartcar_debug/history_sync.py`](../gateway/smartcar_debug/history_sync.py)：`HistorySync`、`resolve_device_id`、报告/manifest 与跳过/校验语义（本 CLI 不修改它）。
- [`docs/PC端历史同步设计.md`](PC端历史同步设计.md)：模块设计与 API（CLI 之前的原型文档）。
- [`docs/保留与归档策略设计.md`](保留与归档策略设计.md)：Edge 保留规划器与自动清理服务（`retention.py`/`retention_service.py`；与本 CLI 尚未接线）。
- `docs/PC日志会话管理.md`、[`docs/变量标注Excel导入导出.md`](变量标注Excel导入导出.md)：2026-12-16 新 PC 方向需求文档（由其他 Agent 落盘；未落盘/未集成前为计划链接）。
- [`docs/E2E_Host_Edge.md`](E2E_Host_Edge.md)、[`tools/e2e_host_edge.py`](../tools/e2e_host_edge.py)：Host/Edge 只读 E2E 冒烟（真机/真实服务路径的参考）。
