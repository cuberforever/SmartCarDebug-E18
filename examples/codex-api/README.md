# Codex API 最小示例（SmartCarDebug 1.0.0）

> 2026-12-16 ｜ 面向 Codex / VS Code 插件的 HTTP 接入示例。  
> 依据：`docs/Codex-后端接入清单.md` 与当前工作树源码（`gateway/smartcar_debug/`，版本 `1.0.0`；`health.capabilities` 15 项含 `annotations`，MCP `tools/list` 19 个）。  
> **状态：示例脚本已在临时 Host/Edge demo（含本机自签 HTTPS）上验证（原验证在 0.4.3 工作树；2026-12-16 17:3x 同步 1.0.0 版本/能力计数后未重跑联网场景）；尚未在 Codex 插件中实跑，也不代表真机/真实 Edge/E18 验收。** 发布后真机增量（OrangePi v1.0.0 + hotfix、`annotations` 真机 HTTP 已验证；旧 build `a7f996…` 时代 10 分钟长录 605.193 s/12102 samples/0 drop/0 gap/11 完整段、RAM+Flash 写 123456 并写回 10 保存成功，旧 build 冷复位恢复未证明；**f475 已于 18:38 受控烧录并运行、Edge 已绑定 `43d6…`**，新 build 冷复位/LOG/短录/写入见 `f475-postflash` 报告（`_local/audit/f475-postflash-validation.md`，19:14 定稿）：两次 nRESET 硬件复位后 Flash 恢复 123456 / 默认 2、LOG 16 条、5 s/90 s 新 build 录制 0 drop/0 gap 均记录通过；最终验收以 lead 汇总为准；`dist/release-v1.0.0/` 是发布时快照、不含 orphan-recovery hotfix，hotfix 包与最新文档以仓库为准）见 发布说明 §5.6，最终以 lead 汇总为准，不是本示例脚本的真机执行记录。示例与说明未修改 `gateway/`、`tests/`、前端、`vscode-extension/`、`E18/`。

## 文件

| 文件 | 用途 |
| --- | --- |
| [quickstart.py](quickstart.py) | 单文件、仅 Python 标准库的可运行示例；默认 dry-run，另有只读、写演示、录制演示、重连模式 |
| [README.md](README.md) | 本页：命令、环境变量、安全边界、验证状态、Codex 对接方式 |
| [docs/Codex-API示例.md](../../docs/Codex-API示例.md) | 完整说明：接口、三个版本字段、F2 默认路由、409/422、History、录制与插件对接 |
| [docs/Codex-后端接入清单.md](../../docs/Codex-后端接入清单.md) | 权威接入清单（冲突时：源码 > 清单 > 本示例） |

`quickstart.py` 是**可运行参考**，包含 dry-run 计划、输出与错误分支，不必整文件搬进插件；接入时核心是 `Gateway`、`build_workspace_command`、`send_replayable`、`show_history`/`history_var_keys` 这几个函数（见下文“如何对接 Codex 插件”）。

## 前置条件

- Python **3.11+**；示例只用标准库（`urllib`/`ssl`/`json`/`argparse`），不需要 `httpx`。
- 一个**已经运行**的 SmartCarDebug 网关：Host 默认 `http://127.0.0.1:8765/api/v1`；直连 Edge 为 `https://<EDGE_IP>:8765/api/v1`。
- 示例不创建 FastAPI app、不使用 TestClient、不读写网关数据库；插件/机器人请通过 HTTP 操作已运行的网关。

试跑时可用仓库自带 demo 模式（会写数据目录，仅用于本地验证）：

```powershell
python -m pip install .
# 终端 A：Host + 两个本地模拟设备
python -m smartcar_debug --mode host --demo --no-browser --data-dir ./_local/host
# 终端 B（可选）：独立 Edge 模拟设备；本机试跑用回环 HTTP 即可
python -m smartcar_debug --mode edge --demo --no-browser --edge-id edge-demo --port 8766 --data-dir ./_local/edge-demo
```

> 真实 Edge 必须 HTTPS + 配对 Bearer；上例的回环 HTTP Edge 仅是本机 demo/dev 的 `require_local` 回退，**不能**照搬到生产。

## 五种用法

```powershell
# 1) 默认 dry-run：不联网，打印全部请求计划与占位符（最安全，适合先抄）
python examples/codex-api/quickstart.py

# 2) 只读：只发 GET，探测 health/workspace/demand/latest/flash/history
$env:SMARTCAR_API = 'http://127.0.0.1:8765/api/v1'
python examples/codex-api/quickstart.py --read-only

# 3) 写演示：新建独立方案 -> scheme_load -> groups_apply -> demand/latest
#    未带 --allow-write 时直接拒绝、不联网
python examples/codex-api/quickstart.py --write-demo --allow-write

# 4) 录制演示：record_start -> 等待 -> record_stop（只对 Edge 或 Host 上的 remote 设备）
python examples/codex-api/quickstart.py --record-demo --allow-write

# 5) 重连：POST /devices/{device_id}/reconnect（会重建会话、可能短暂中断采样）
python examples/codex-api/quickstart.py --reconnect --allow-write
```

常用组合：

| 命令 | 位置 | 效果 |
| --- | --- | --- |
| `--dry-run --write-demo` | 任意 | 只预览写演示的 3 个 POST body，不联网 |
| `--write-demo --allow-write --remote-default-route` | Host + 已选中的远端设备 | 仅 `scheme_create`/`scheme_load` 省略 `device_id`/`session_id`，演示 F2 默认路由；`edge_revision` 仍必带；`groups_apply` 仍显式带齐 |
| `--read-only --skip-history-error-probes` | 只读 | 跳过有意触发 404/422 的两个 History 探针 |
| `--record-seconds 3` | 录制演示 | 修改录制时长（示例限制 0.5–10 秒） |

## 环境变量

凭据只从环境变量读取，**不要**写进命令、脚本或仓库；示例不会打印 token。

| 变量 | 说明 |
| --- | --- |
| `SMARTCAR_API` | 网关 API 根地址；也可用 `--base-url`，默认 `http://127.0.0.1:8765/api/v1` |
| `SMARTCAR_TOKEN` | **Edge 原始配对 token**（不是 `[pairing]` 里的 SHA-256 摘要）；Host 回环调用不需要。非回环 HTTP 会拒绝携带 |
| `SMARTCAR_CA_FILE` | 可选，HTTPS 私有 CA/自签证书的 PEM；也可用 `--ca-file`。不提供则使用系统信任库 |
| `SMARTCAR_DEVICE_ID` | 目标设备 key（Host 的 `devices[*].device_id`）；默认取 `workspace.selected`，也可用 `--device-id` |
| `SMARTCAR_CLIENT_ID` | 插件实例级固定 `client_id`（1–100 字符），默认 `codex-api-example` |
| `SMARTCAR_DEMO_SCHEME` | 写演示的新方案名；默认 `Codex示例-<UTC时间戳>-<4位随机>`；重名会 409，不会覆盖已有方案 |
| `SMARTCAR_DEMO_KEYS` | 可选，逗号分隔的 32 位小写 hex 变量 key，覆盖写演示的自动取变量（仅 1–32 个） |
| `SMARTCAR_DEMO_PERIOD_MS` | `SMARTCAR_DEMO_KEYS` 的周期（ms），默认 100；1–65535 |
| `SMARTCAR_HISTORY_VAR_KEYS` | 可选，逗号分隔的 history samples 变量 key；默认取会话 `variables` 的前 2 个 |

PowerShell 示例（token 请从密钥管理处读取，不要提交）：

```powershell
$env:SMARTCAR_API = 'https://<EDGE_IP>:8765/api/v1'
$env:SMARTCAR_TOKEN = '<从密钥管理处读取的原始 pairing token>'
$env:SMARTCAR_CA_FILE = '<可信 CA PEM 路径>'
python examples/codex-api/quickstart.py --read-only
```

## 示例演示了什么

- **只读（`--read-only`）**：`GET health` → `GET workspace` → `GET demand` → `GET latest` → `GET flash` → `GET history/sessions` → `GET history/samples`；最后有意发两个只读 GET 验证 History 的 **404**（未知 session）与 **422**（`page=0`）。
- **写演示（`--write-demo --allow-write`）**：读取全新 `workspace` → `scheme_create`（只建不激活）→ 重新读取 → `scheme_load` → 重新读取并取 `device_schemes[dev].groups_revision` → `groups_apply`（整组替换）→ 回读 `workspace`/`demand`/`latest`。
  - `base_revision` 取 Host 顶层 `workspace.revision`；
  - `edge_revision` 仅远端带，取 `devices[remote].edge_revision`；
  - `base_groups_revision` 取 `device_schemes[dev].groups_revision`（远端必须是 Edge 计数，不能用顶层 `workspace.groups_revision`）。
- **409 刷新**：`scheme_*`/`groups_apply` 仅对 `工作区版本已更新`/`车端方案版本已更新`/`订阅组版本已更新` 三类 409 重试：先 `GET /workspace` 重算所有令牌，换新 `request_id`，默认等 0.5 秒（`--retry-delay`）。**422 从不自动重试**；方案重名、`request_id` 复用、会话切换等非版本 409 也不重试。
- **远端 selected 默认路由（F2）**：默认始终显式带 `device_id + session_id + edge_revision`；加 `--remote-default-route` 才演示仅 `scheme_create`/`scheme_load` 省略 `device_id`/`session_id`。`groups_apply` 不参与默认路由，始终显式带齐。详见 [docs/Codex-API示例.md](../../docs/Codex-API示例.md)。
- **History**：`var_keys` 是**单个逗号字符串**（如 `var_keys=k1,k2`，URL 编码可能显示 `%2C`；不是 `var_keys=k1&var_keys=k2`）；`max_points` 是每个变量序列上限。404（未知 session）、422（非法参数）、500（内部错误）不互相伪装；远端经 Host 代理时保留 Edge 的 404/422/5xx。
- **录制**：只在 Edge（或 Host 代理 `source=="remote"` 设备）执行；Host + 本地设备直接跳过并说明会 422。`record_start` 有副作用，不自动重试；`record_stop` 在 `finally` 中收尾，仅对版本 409 用最新快照重试（幂等停止，避免录制悬空）。
- **重连**：`POST /devices/{device_id}/reconnect`，body 可空或 `{"session_id": "..."}`；404/409/422 均不自动重试。**不会**执行任何 `action=="write"` 写参数，也**没有** Flash 写/擦除/恢复调用；`GET /flash` 只读。

## 安全与授权

1. **默认不联网**：无动作参数或带 `--dry-run` 时只打印计划。
2. **只读仅 GET**：`--read-only` 不发 POST。
3. **真实写操作必须显式授权**：`--write-demo`/`--record-demo`/`--reconnect` 缺 `--allow-write` 时直接退出（码 2），不会发任何请求。
4. **写演示有真实副作用**：会在目标侧新建一个方案并切换活动方案；不覆盖、不删除旧方案，也不会自动恢复旧活动方案。`groups_apply` 是整组替换目标当前 build 的组；请先确认目标设备/车辆与当前任务。
5. **不要对真机随意跑录制/重连**：两者都会中断或改变当前会话/录制状态；`--record-demo` 仅用于 Edge/远端数据源，不要把 Host 本机录制当可用功能。
6. **token 只在环境变量**：示例拒绝把 Bearer 发往非回环 HTTP；直连 Edge 必须 `https://` 且 `/health.paired==true`。不要把配置里的 SHA-256 当 token 发送。
7. **不发送 `Origin`**：Host 对带 `Origin` 的请求要求恰好等于当前 `scheme://<Host 头>`（默认即 `http://127.0.0.1:8765`），否则 403；示例由 urllib 默认不发。浏览器/插件若自行添加 `Origin` 需自行匹配。

## 如何对接 Codex 插件（不覆盖 `vscode-extension/`）

本目录是**独立示例**，不会被自动打包进 VS Code 插件，也没有改 `vscode-extension/` 的任何文件。建议由插件 owner 在插件分支里按以下方式接入：

1. 保留插件现有的 Host 启动、串口连接、WebView 与命令；不要把 `quickstart.py` 整体覆盖到现有扩展代码。
2. 抄 `Gateway`（HTTP/JSON/Bearer/CA 与错误解析）、`build_workspace_command`（三个版本字段）、`send_replayable`（409 刷新）和 `show_history`/`history_var_keys`（History 分支）这几个函数，按插件 TypeScript 结构移植；也可先直接以子进程运行 `quickstart.py --read-only` 做连通性诊断。
3. 快照只信 `GET /workspace`；生效需求看 `GET /demand`，不要用旧 `watch` 镜像当需求真值；编辑组前先读 `device_schemes[dev].groups`，整组 `groups_apply`；旧插件本地 `workspaceState` 分组用 `groups_migrate` 一次性迁移。
4. 远端设备始终使用 Host 的 `edge-…` key、`devices[remote].edge_revision` 与 `device_schemes[remote].groups_revision`；推荐显式传 `device_id`/`session_id`/`edge_revision`。F2 默认路由只是兼容行为，不要依赖旧版本没有它的部署。
5. 错误 UX 按 409/422/404/403/5xx 分支；409 重试只用于可重放方案/组操作；`write`/录制开始不要自动重放；History 404 显示“会话不存在”，422 展示 `detail`，500 不要伪装成空结果。
6. 完整流程、示例 body 与边界见 [docs/Codex-API示例.md](../../docs/Codex-API示例.md) 和 [docs/Codex-后端接入清单.md](../../docs/Codex-后端接入清单.md)。**本轮没有修改、编译或运行 Codex 插件。**

## 已验证 / 未验证

**已在临时目录 + 本机回环 demo 上验证（仅作示例正确性证据，不代表真机验收）**

- `py_compile` 通过；默认 dry-run、`--remote-default-route` 预览正常。
- Host demo（本地 demo 设备）：`--read-only` 全流程（含 History 404/422 探针）；`--write-demo --allow-write`（revision 0→1→2→3、groups_revision 0→1、`demand.variables=2`、`latest` 有值）；`--record-demo` 在 Host 本地按预期跳过；`--reconnect` 返回 422 并按错误分支退出。
- Edge demo（回环 HTTP 开发回退）：`--write-demo`、`--record-demo`（录制约 2 秒，42 samples/1 segment，历史 `completed`）、`--read-only` 查回 sessions/samples。
- 临时自签 HTTPS Edge + Host `POST /api/v1/edges`（仅本机测试 CA；未把凭据写入仓库）：直连 Edge 的 HTTPS+Bearer 只读；Host 代理远端设备的只读、写演示、`--remote-default-route` 写演示、录制演示与历史查询；缺少 token 时按 `paired` 错误退出；远端 demo 重连 409 不重试。
- 内存 stub：409 后重新取快照并刷新三个版本字段、每次新 `request_id`、F2 省略规则、422 不重试、非版本 409 不重试。

**尚未验证 / 明确边界**

- **没有在 Codex 插件中实跑**；没有修改 `vscode-extension/`，也没有验证插件 UI 分支。
- 没有连接真实 E18、真实香橙派 Edge、真实 Host↔Edge 部署；没有执行真实参数写入、Flash 写入/擦除/恢复。
- 发布后其他 Agent 在 OrangePi/E18 上的真机验证（见 发布说明 §5.6）不改变“本示例脚本未在真机运行”的事实；示例中的 1.0.0 版本/15 项能力/19 工具为文档同步，未在真机回放。
- 没有对真实 HTTPS 的 Edge 409 轮询时序做压测；示例默认等待 0.5 秒（源码轮询周期约 0.35 秒，清单建议约 350–500 ms）。
- 写演示/录制在真实设备上的影响需由操作者按现场授权判断；示例不会自动清理它创建的新方案。

完整验证记录、接口表和对接细节见 [docs/Codex-API示例.md](../../docs/Codex-API示例.md)。
