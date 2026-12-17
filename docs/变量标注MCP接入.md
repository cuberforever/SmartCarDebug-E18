# 变量标注 MCP 接入说明（开发者可选只读通道；已接入实际 MCP Server）

2026-12-16 第二轮 ｜ SmartCarDebug-E18 ｜ 子任务 `annotation-api/mcp-wiring` ｜ 状态：**已接入、测试通过**

相关文档：[变量标注与标签设计](变量标注与标签设计.md)、[后端 P1 接口说明](后端-P1-接口说明.md)、
[变量标注 HTTP 接入](变量标注HTTP接入.md)、[标注源码上下文接线](标注源码上下文接线.md)、
V5 需求收敛-调试与数据管理。

> **当前交付口径（2026-12-16 用户最新决定）**
>
> 1. **先交付人工标注系统正式版 v1.0；AI 完全延期。** 普通用户通过**前端 + HTTP 人工标注**独立使用
>    标注功能，**不依赖 MCP、AI 候选或本地 Codex 会话**。
> 2. `annotation_mcp.py` 保留为**开发者可选只读通道**：本轮只把
>    `smartcar_search_annotations` / `smartcar_get_annotation` / `smartcar_suggest_annotation`
>    三个只读/不落库工具接入实际 stdio MCP Server 的 `tools/list` / `tools/call`。
>    **写工具 `smartcar_annotate_variable` 不注册**；`suggest` 不自动保存、不自动 `force`。
> 3. **不放宽、不新建授权/权限体系**；未来 AI 统一走模型 API 配置（本轮未实现），不依赖本地 Codex 会话。
> 4. 本轮无真机、真实 Edge、真实模型、网络模型调用、MCU LOG 或新增前端结论；测试只覆盖本地临时
>    SQLite、回环/模拟网关与真实 stdio 子进程（无硬件）。

> **发布后状态（2026-12-16 18:38 烧录后；新 build 验证见 `f475-postflash` 报告，最终真机结论以 lead 汇总为准）**：OrangePi 已安装 v1.0.0 并部署 orphan-recovery hotfix；真机 `health` 返回 15 项 `capabilities`（含 `annotations`），`annotations` 真机 HTTP 已验证；**旧 build `a7f996…` 时代真实测试**：10 分钟长录 605.193 s / 12102 samples / 0 drop / 0 gap / 11 完整段、RAM+Flash 写 123456 并写回 10 保存成功（`flash=saved`）；3 种 USB 层复位均未复位 MCU（`boot_id` 未变），**旧 build 的 Flash 冷启动恢复未证明**；**f475 已于 18:38 受控烧录并运行、Edge 已绑定 `43d6…`**（旧参数被跳过、`test_instance.y` 默认 2（旧参数扇区已被新 PERSIST 覆盖）；`E18/tmp` 仍为 f07f 重建状态，勿无 `-r` 增量构建）；新 build 冷复位/LOG/短录/写入见 `f475-postflash` 报告（`_local/audit/f475-postflash-validation.md`，19:14 定稿）：两次 nRESET 硬件复位后 Flash 恢复 123456 / 默认 2、LOG 16 条、5 s/90 s 新 build 录制 0 drop/0 gap 均记录通过；最终验收以 lead 汇总为准；真实 abrupt Edge reboot 后遗留的 orphan 历史会话已由 hotfix 标记 `incomplete`。**MCP 经真实 Edge/真机的工具调用仍未验证**（本文测试仍为临时 SQLite/回环/真实 stdio 子进程，无硬件；以上旧 build 写入/长录不是经 MCP 通道）。当前全量复跑 **964 tests / OK（skipped=2）/ 185.978s**（以实际复跑为准，见 发布说明 §5.6）。

## 0. 状态与证据

| 项 | 状态 |
| --- | --- |
| [`gateway/smartcar_debug/mcp_server.py`](../gateway/smartcar_debug/mcp_server.py) | **已接线**：新增 `--data-dir` / `SMARTCAR_MCP_DATA_DIR`、`build_annotation_toolkit()` / `close_annotation_toolkit()`；`main()` 启动时创建一次共享 `VariableAnnotations`；`tools/list` 合并只读三工具（共 23 个）；`tools/call` 分发；`INSTRUCTIONS` 与启动 stderr 行更新 |
| [`gateway/smartcar_debug/annotation_mcp.py`](../gateway/smartcar_debug/annotation_mcp.py) | 工具行为/契约未变；仅更新模块说明（已接入只读三工具、写原型不注册）。可选写工具原型与 `AnnotationToolkit` 保留 |
| [`tests/test_annotation_mcp_wiring.py`](../tests/test_annotation_mcp_wiring.py) | **新增、18 项通过**：真实 `McpStdioServer` 分发 + `main()` 单实例 + 真实 `python -m smartcar_debug.mcp_server` 子进程 |
| [`tests/test_mcp.py`](../tests/test_mcp.py) | **仅必要增量**：`tools/list` 精确断言更新为「20 个基础工具 + 3 个标注工具」、保留旧工具断言；`StdioEndToEndTests` 传 `--data-dir` 并调用一次 `smartcar_search_annotations`。**42 项全绿** |
| [`tests/test_annotation_mcp.py`](../tests/test_annotation_mcp.py) / [`tests/test_annotation_source.py`](../tests/test_annotation_source.py) | 未修改；回归通过：40 项 / 20 项（1 skipped） |
| `mcp_tools.py`、`__main__.py`、`app.py`、`annotation_routes.py`、`annotations.py`、`web/`、E18 | **本任务未修改**（`app.py`/`annotation_routes.py`/`annotations.py`/`web/` 由并行子任务接线人工标注 HTTP/UI；`mcp_tools.py` 仍只有旧 16 工具） |
| 前端人工标注 / Codex / 未来模型 API | 不在本任务范围；见 §5 边界。其他文档中曾称「MCP 未接标注 / 16 个工具」的段落已由 2026-12-16 17:3x 文档收尾同步：P2、Codex 接入清单、docs/README 等已改为 19 工具/15 capabilities；历史快照段落保留并标注（见 §7 第 8 条） |
| 真机 / 真实板卡 / 真实 Edge / 真实 LLM | **未涉及**。候选默认只跑内置确定性 `heuristic-v1`（不读本地文件、不发网络请求） |

复跑命令（venv 无 pytest；本机 Python 3.12.14）：

```powershell
$py = "D:\work\SmartCarDebug-E18\_local\orangepi\venv-pc-test\Scripts\python.exe"
$env:PYTHONWARNINGS = "ignore"; $env:PYTHONIOENCODING = "utf-8"
& $py -m unittest tests.test_annotation_mcp tests.test_annotation_source tests.test_annotation_mcp_wiring -v
& $py -m unittest tests.test_mcp -v
```

实测（2026-12-16，本机，临时 SQLite/回环/子进程，无真机）：

| 测试模块 | 结果 | unittest 用时 | 含解释器启动的墙钟 |
| --- | --- | --- | --- |
| `tests.test_annotation_mcp` | 40 tests, OK | 2.961 s | 4.17 s |
| `tests.test_annotation_source` | 20 tests, OK（1 skipped） | 1.391 s | 2.44 s |
| `tests.test_annotation_mcp_wiring` | 18 tests, OK | 2.846 s | 4.37 s |
| `tests.test_mcp` | 42 tests, OK | 19.388 s | 22.27 s |
| 四模块合并（上述命令一次运行） | **120 tests, OK（1 skipped）** | 27.712 s | 31.04 s |

## 1. 实际接入方式（已落地）

```text
MCP client（DeepSeek Harness / 任意 stdio MCP 客户端）
        │  stdio：每行一条 JSON-RPC 2.0
        ▼
python -m smartcar_debug.mcp_server
        ├─ 20 个基础工具：McpToolkit ── UrllibGatewayClient ── HTTP ──> 网关 API（行为不变）
        └─ 新 3 个标注工具：AnnotationToolkit ── VariableAnnotations（启动时创建一次）
                                                └─ Store(data_dir) ──> gateway.sqlite3（与网关同一数据目录）
```

1. **本地数据目录**：MCP Server 是独立 stdio 进程，不通过 HTTP 调标注接口，而是直接只读网关的
   SQLite 数据目录（`gateway.sqlite3`）。新增配置：
   - `--data-dir <path>`，或环境变量 `SMARTCAR_MCP_DATA_DIR`，CLI 优先；
   - 默认 `~/.smartcar-debug/host`（与 Host 网关默认 `data_dir` 一致；`SMARTCAR_MCP_DATA_DIR=""` / `--data-dir ""` 回退默认）；
   - **必须与网关启动时的 `--data-dir` / 配置 `data_dir` 指向同一目录**。Edge / 香橙派（如
     `/var/lib/smartcar-debug`）或自定义目录须显式传 `--data-dir` 或设 `SMARTCAR_MCP_DATA_DIR`。
     指向不存在的目录时 `Store` 会新建空库，工具只会返回空结果（不是报错）；请核对启动 stderr
     的 `[smartcar-mcp] ready ... annotations=<dir> (read-only)` 一行。
2. **启动时创建一次、全请求共享**：`main()` 在 `--check` 分支之后、进入 stdio 循环之前调用
   `build_annotation_toolkit(config)`：`Store(Path(config["data_dir"]))` → `VariableAnnotations(store)` →
   `AnnotationToolkit(annotations)`（**不传** `annotate_auth_path`）。返回的同一个 `AnnotationToolkit`
   及其唯一 `VariableAnnotations` 实例挂在 `McpStdioServer.annotation_toolkit` 上，每个 `tools/call` 复用，
   不会每请求新建连接/实例。退出时 `finally` 先 `toolkit.close()` 释放旧工具租约，再
   `close_annotation_toolkit()` 关闭标注库连接。
   - 说明：网关进程与 MCP 进程是**两个进程、各自一个连接**，共享的是同一 SQLite 文件（WAL +
     `busy_timeout=5000` + 数据层 `RLock` / `BEGIN IMMEDIATE`），不是跨进程共享同一个 Python 对象。
     「同一个 `VariableAnnotations` 实例」指 MCP 进程内三个工具共用启动时创建的那一个实例。
   - 库初始化失败（路径不可写、库损坏/不兼容等）时服务器在 stderr 打印
     `标注库初始化失败（data_dir=...）` 并 **退出码 2**，不会静默列出不可用的标注工具。
   - `--check` 仍只做网关连通性自检（`smartcar_status`），**不打开**标注库；标注接线通过
     `tools/list` / `tools/call` 或新测试验证。
3. **`tools/list`**：返回 `mcp_tools.tool_definitions() + annotation_tool_definitions(include_write=False)`。
   20 个基础工具含 4 个分组工具，随后追加三个只读标注工具：
   `smartcar_search_annotations`、`smartcar_get_annotation`、`smartcar_suggest_annotation`（共 23 个）。
   **绝不合并写入工具**，即使调用方传入一个配置了授权文件的 `AnnotationToolkit`。
4. **`tools/call` 分发**：名字在 `ANNOTATION_TOOL_NAMES` 且服务器持有 `annotation_toolkit` 时走
   `annotation_toolkit.call_tool(name, arguments)`；其余仍走 `self.toolkit.call_tool(name, arguments)`。
   - 业务/参数错误抛 `smartcar_debug.mcp_tools.ToolError` → 与旧工具一致的 `isError: true` 工具结果
     （`structuredContent` 与 `content[0].text` 相同）；
   - 未知工具、写工具、缺 `name`、`arguments` 非对象 → 仍为协议层 JSON-RPC `-32602`；
   - 未注入 `annotation_toolkit` 直接构造 `McpStdioServer(toolkit)` 时仅返回 20 个基础工具；
     生产 `main()` 始终注入。
5. **`initialize.instructions`**：在原有说明后追加「标注只读三工具 + suggest 不落库 + MCP 不注册写工具」；
   原 `smartcar_write_parameters` 等说明保留。
6. **无新增授权系统**：没有独立只读 token、角色、scopes、配额、二次确认令牌或额外 Origin/CSRF；
   MCP 侧沿用 stdio 本地进程信任边界；写工具直接不注册。

## 2. 启用工具（3 个只读 / 不落库）

| 工具名 | 写库 | 行为 | 主要依赖 |
| --- | --- | --- | --- |
| `smartcar_search_annotations` | 否 | 搜索**已保存**标注；支持 `query`、`build_id`、`var_key` 精确、`tag` 精确（大小写不敏感）、`file` 子串、`provenance`、`limit`(1–500，默认 50)、`offset`；每项含 `annotation` + 只读索引 `variable` 元数据 | `VariableAnnotations.search()`；`idx` 只读 |
| `smartcar_get_annotation` | 否 | 按 `(build_id, var_key)` 取当前标注 + 索引变量元数据；未标注 `found=false`、`annotation=null`（索引存在仍给 `variable`）；未知变量 `variable=null`；孤儿标注 `variable=null` 带 `warnings` | `VariableAnnotations.get()` + `idx` 只读；兜底 `search()` |
| `smartcar_suggest_annotation` | 否（**永不写**） | 用索引变量元数据 + 调用方传入的 `source_text` 调 `suggest_from_source` 生成候选；返回 `candidates`、`candidate`、`persisted:false`、`requires_confirmation:true`、当前已保存 `annotation`（只读上下文） | `VariableAnnotations.suggest_from_source()`；默认内置 `heuristic-v1`；无 DB 写入、无文件读取、无网络 |

模块常量/接口（`annotation_mcp.py`，行为未变）：

- `ANNOTATION_TOOL_NAMES = ("smartcar_search_annotations", "smartcar_get_annotation", "smartcar_suggest_annotation")`
- `ANNOTATION_WRITE_TOOL_NAME = "smartcar_annotate_variable"`、`ALL_ANNOTATION_TOOL_NAMES`（含写工具）
- `annotation_tool_specs(include_write=False)` / `annotation_tool_definitions(include_write=False)`：返回新拷贝
- `AnnotationToolkit(annotations, *, annotate_auth_path=None, suggest_provider=None, clock=None)`；默认只读三工具
- `build_annotation_handlers(annotations, **kwargs)`：直接调用/注入用的 `{tool_name: callable}`（MCP Server 实际用 `AnnotationToolkit.call_tool`）

### 2.1 示例

`tools/list`（节选，标注工具追加在 20 个基础工具之后）：

```json
{
  "tools": [
    {"name": "smartcar_status", "...": "基础工具"},
    {"name": "smartcar_search_annotations", "description": "搜索已保存的变量标注与人工 tags…", "inputSchema": {"type": "object", "properties": {"query": {"type": "string"}, "build_id": {"type": "string"}, "var_key": {"type": "string"}, "tag": {"type": "string"}, "file": {"type": "string"}, "provenance": {"type": "string", "enum": ["manual", "code-ai", "imported"]}, "limit": {"type": "integer", "minimum": 1, "maximum": 500}, "offset": {"type": "integer", "minimum": 0}}, "additionalProperties": false}},
    {"name": "smartcar_get_annotation", "description": "按 build_id + var_key 获取一条已保存标注及其索引变量元数据…", "inputSchema": {"type": "object", "properties": {"build_id": {"type": "string", "maxLength": 128}, "var_key": {"type": "string", "maxLength": 256}}, "required": ["build_id", "var_key"], "additionalProperties": false}},
    {"name": "smartcar_suggest_annotation", "description": "AI 候选（不保存）…", "inputSchema": {"type": "object", "properties": {"build_id": {"type": "string"}, "var_key": {"type": "string"}, "source_text": {"type": "string", "maxLength": 500000}}, "required": ["build_id", "var_key", "source_text"], "additionalProperties": false}}
  ]
}
```

`tools/call` 搜索（成功，`isError:false`；`content[0].text` 为 `structuredContent` 的 JSON 字符串）：

```json
{
  "jsonrpc": "2.0", "id": 3, "method": "tools/call",
  "params": {"name": "smartcar_search_annotations", "arguments": {"tag": "速度"}}
}
```

```json
{
  "ok": true,
  "query": {"query": null, "build_id": null, "var_key": null, "tag": "速度", "file": null, "provenance": null, "limit": 50, "offset": 0},
  "items": [
    {"annotation": {"build_id": "aaaa…", "var_key": "2020…", "display_name": "左轮实际速度", "description": "…", "unit": "m/s", "range": {"min": -5, "max": 5}, "enum_labels": {}, "tags": ["速度", "左轮"], "provenance": "manual", "confidence": null, "author": "tester", "created_at": 1700000000000, "updated_at": 1700000000000, "revision": 1},
     "variable": {"key": "2020…", "name": "speed_left", "file": "control/speed_control.c", "type_name": "float", "scope": "global", "line": 1}}
  ],
  "total": 1, "limit": 50, "offset": 0, "has_more": false,
  "annotation_semantics": {"state": "current_at_query_time", "is_recording_snapshot": false, "applies_to": "variable_annotations keyed by (build_id, var_key)", "note": "…", "vs_mcu_log": "…"}
}
```

`smartcar_get_annotation` 返回 `{ok, found, build_id, var_key, annotation, variable, annotation_semantics}`；
未标注时为 `found:false, annotation:null` 并附 `hint`；未知变量 `variable:null`；孤儿标注带 `warnings`。

`smartcar_suggest_annotation`（不落库）：

```json
{
  "jsonrpc": "2.0", "id": 5, "method": "tools/call",
  "params": {"name": "smartcar_suggest_annotation",
             "arguments": {"build_id": "aaaa…", "var_key": "2020…", "source_text": "// 左轮实际速度，单位: m/s\nfloat speed_left = 0.0f;\n"}}
}
```

```json
{
  "ok": true, "build_id": "aaaa…", "var_key": "2020…",
  "var": {"key": "2020…", "name": "speed_left", "file": "control/speed_control.c", "type_name": "float", "scope": "global", "unit": null, "line": 1},
  "generator": "heuristic-v1", "provenance": "code-ai",
  "persisted": false, "requires_confirmation": true,
  "candidates": [{"fields": {"description": "左轮实际速度", "unit": "m/s", "range": {"min": -5, "max": 5}, "tags": ["speed", "left"]}, "confidence": 0.75, "field_confidence": {"…": "…"}, "evidence": ["…"], "notes": "…"}],
  "candidate": {"…等于 candidates[0]…": "…"},
  "warnings": ["候选只是推断，不是事实；未写入数据库。…", "当前已有 manual 标注；候选未保存，且 AI 写路径也不会覆盖人工/导入标注。"],
  "annotation": {"…查询时当前已保存标注，只读上下文，不是候选…": "…"},
  "variable": {"…": "…"}, "ai_overwrite_protected": true,
  "annotation_semantics": {"state": "current_at_query_time", "is_recording_snapshot": false, "…": "…"},
  "hint": "候选未保存（persisted=false）。当前标注来源为 manual，AI/code-ai 不能自动覆盖；…"
}
```

要点（均由新 wiring 测试覆盖）：

- **`persisted` 恒为 `false`**；`candidate == candidates[0]`；wiring 前后整库（标注/标签/修订/meta/state/idx）
  完全一致，随后 `get` 仍 `found:false`、`search` 仍无结果；修订行数不变。
- `source_text` 只来自调用方；本工具**不读取本地文件**，入参不接受 `source_file`/`source_path`/`path`/`provider`/
  `save`/`persisted`/`force`（未知参数一律 `INVALID_ARGUMENT` 且不写库）。`annotation_source.py` 的本地源码窗口
  能力**未接入** MCP（保持独立模块，见该模块文档与 §7）。
- 当前已有 `manual`/`imported` 标注时 `ai_overwrite_protected:true`，返回的 `annotation` 原样为当前标注，
  `warnings`/`hint` 明确不覆盖；仍有 `persisted:false`。
- 索引中不存在的变量 → `VARIABLE_NOT_FOUND`（不凭空猜变量名）；`source_text` 缺失/类型错/超 500,000 字符 →
  `INVALID_ARGUMENT`。
- 参数错误/业务 `ToolError`（如 `limit=0`、`provenance` 非法、缺必填、未知参数）→ 工具结果 `isError:true`，
  `structuredContent.error.code` 为稳定错误码；HTTP 网关不被调用（测试断言 stub 客户端 `calls == []`）。

### 2.2 语义：当前态、录制快照与 MCU LOG

每个工具响应（含写原型）都带同一份 `annotation_semantics`：

```json
{
  "state": "current_at_query_time",
  "is_recording_snapshot": false,
  "applies_to": "variable_annotations keyed by (build_id, var_key)",
  "note": "返回的 annotation/tags 是查询时的当前标注，不是录制时快照。…",
  "vs_mcu_log": "变量标注是上位机侧元数据…不是 MCU LOG：不下发 MCU、不写入 LOG 文本、不改变采样/订阅/录制/参数写入，也不受 LOG 调用点规则控制。…"
}
```

| 概念 | 存储/归属 | 修改是否影响设备 | 与 MCP 标注工具关系 |
| --- | --- | --- | --- |
| 变量标注 `annotation`（含 `tags`） | 网关 SQLite `variable_annotations` 等 4 张表；按 `(build_id, var_key)` | **否** | MCP 只读/建议对象；始终是查询时当前态 |
| 录制时标注快照 / 定义版本 | **当前不存在**（`history` 未冻结） | — | 不提供、不声称提供快照 |
| MCU 原始 LOG / 调用点规则 | 固件 `LOG(...)` 与日志系统 | 由 LOG 订阅/规则决定 | MCP 标注工具不读取、不修改、不发送 |

## 3. 写工具 `smartcar_annotate_variable`：原型保留，MCP 不注册

- **MCP Server 不注册**：`tools/list` 没有该工具；`tools/call` 调用它返回 JSON-RPC `-32602 Unknown tool`。
  即使调用方在 Python 里构造了带 `annotate_auth_path` 的 `AnnotationToolkit` 并传给 `McpStdioServer`，
  Server 仍只合并 `annotation_tool_definitions(include_write=False)`、只分发 `ANNOTATION_TOOL_NAMES`
  （新测试 `test_server_never_exposes_write_tool_even_when_toolkit_has_grant` 覆盖，且不写库）。
- **没有 MCP 授权参数**：不存在 `--annotate-auth` / `SMARTCAR_MCP_*ANNOTATE*` 等启动项；没有新增令牌/角色/审批系统。
- **原型仍在 `annotation_mcp.py`**：`AnnotationToolkit(annotations, annotate_auth_path=<人工授权 JSON>)`
  可在 Python 中显式启用 `smartcar_annotate_variable`（本任务未改其行为）；`tests/test_annotation_mcp.py`
  的 40 项仍覆盖它。它仅供原型/单元测试，不是 MCP 能力，也不是人工标注主流程的入口。
- 原型约束（未变）：写来源固定 `code-ai`、`force=False`；无 `force`/`provenance`/`author` 入参；授权文件按
  `grant_id`/`build_id`/`var_keys`/`expires_at`/`max_writes` 校验且每次重读；永不覆盖 `manual`/`imported`
  （`PROVENANCE_PROTECTED`）；需要索引中存在的变量与正确 `expected_revision`。默认关闭时 `tool_names`
  只有三个只读工具，直接调用写工具报 `ANNOTATION_WRITE_NOT_ENABLED`。

## 4. 原型既有契约（未变，供维护者/后续 AI API 参考）

- 只读工具入参 `additionalProperties:false`；`build_id` ≤128、`var_key` ≤256（非空、无空白/控制字符）；
  `query` ≤1000；`limit` 1–500；`offset` ≥0。
- `search` 的 `var_key` 精确过滤在工具层实现：把它作为附加词并入 `query` 逐页扫描后按
  `annotation.var_key == var_key` 精确过滤，再分页（`total`/`has_more` 准确；最坏 O(命中总数) 读；
  未改为原生 SQL 等值参数）。`file` 只对 `idx` 中存在变量生效，孤儿标注在带 `file` 时被排除。
- 变量元数据读取复用数据层只读内部 helper（`_lock` + `_conn()` + `_load_index_map`，失败降级）；
  `get` 在记录存在但元数据缺失时用 `search()` 兜底。若未来重构这些私有名字需同步适配。
- 错误码：`INVALID_ARGUMENT`、`VARIABLE_NOT_FOUND`、`ANNOTATION_STORE_BUSY`、`ANNOTATION_STORE_ERROR`、
  `ANNOTATION_SUGGEST_FAILED`、`ANNOTATION_CLOCK_ERROR`；写原型另有 `ANNOTATION_WRITE_NOT_ENABLED`、
  `ANNOTATION_WRITE_DENIED`、`PROVENANCE_PROTECTED`、`REVISION_MISMATCH` 等。旧工具错误码/行为不变。
- `annotation_mcp` 对 `ToolError` 延迟导入，避免 `mcp_tools ↔ annotation_mcp` 导入环；不依赖 `mcp` SDK。

## 5. 与人工标注前端 / HTTP / Codex / 未来 AI 的联动边界

- **普通用户人工标注主线（不是本任务）**：前端页面 → 网关 HTTP `/api/v1/annotations*`（并行任务
  `http-router` / `app-wiring` / `web-ui`）→ 网关进程 `app.state.annotations` → 同一 `gateway.sqlite3`。
  人工用户**不需要**启动 MCP、不需要 Codex、不需要 AI 候选；MCP 不是普通用户使用标注功能的前提。
- **MCP 是开发者可选只读通道**：三个工具直接读同一数据目录；不代理 HTTP，不调用前端，不修改人工标注；
  因此前端保存后 MCP 下次调用即可看到；MCP 只读工具不会反向写库。人工标注与 MCP 候选互不依赖。
- **AI 延期**：`smartcar_suggest_annotation` 仅作为开发者可选的原型候选通道保留；它不是 AI 自动写路径，
  不自动采纳、不自动 `force`、不落库。**未来 AI 统一走模型 API 配置**（服务端配置、显式授权/审计边界另议），
  **不依赖本地 Codex 会话**；本轮未实现任何模型 API 接入、配置项、提示词或客户端联动。
- **Codex**：本任务未改 Codex 配置/示例文档；MCP 不要求 Codex 在本地运行，任何 stdio MCP 客户端均可调用。
- **Host/Edge 远端**：MCP 标注工具只读本地 `data_dir` 的 SQLite；直连远端 Edge 的 MCP 不会代理/同步远端
  标注库（Host↔Edge 标注转发、双向同步、冲突合并均未做）。远端场景请指向本机网关数据目录或后续按需扩展。
- **不触碰**：history/录制/LOG/采样/参数写入/Flash/串口；标注与 `annotation.tags` 不进入 MCU LOG。

## 6. 测试覆盖（本轮新增/调整）

### 6.1 `tests/test_annotation_mcp_wiring.py`（18 项，新增）

全部使用临时 `Store`（文件型 SQLite）+ stub 网关客户端（只供旧工具）+ 真实 `McpStdioServer` 分发；
无串口、无网络、无真实模型、无 MCP SDK。子进程用例真实运行
`python -m smartcar_debug.mcp_server --data-dir <临时目录>` 并走换行 stdio。

| 测试类 | 数量 | 覆盖 |
| --- | --- | --- |
| `AnnotationWiringConfigTests` | 4 | `--data-dir`/`SMARTCAR_MCP_DATA_DIR`/默认 `~/.smartcar-debug/host`/空值回退；`build_annotation_toolkit` 只读、读同一 DB；`main()` 单次构建标注 toolkit（6 条请求仅 1 次、同一实例、stderr 含 `annotations=`、退出关闭连接）；写工具即使 toolkit 配了授权也不注册/调用为 `-32602` 且不写库 |
| `AnnotationWiringProtocolTests` | 13 | `tools/list` 精确 = 20 个基础工具 + 3 个标注工具（共 23）、schema 与模块定义一致、无写工具/无 force；`initialize.instructions`；search 成功/语义/分页/空结果/不碰 HTTP；get 已标注/未标注/未知/孤儿；suggest 未标注不落库（整库快照、修订数、后续 get/search）；suggest 对 manual 保护；参数 `force/save/persisted/provider/source_file/source_path/path` 被拒；未知变量 `VARIABLE_NOT_FOUND`、缺 `source_text`；15 组参数错误 → `isError` 且不写库；未知工具/写工具/缺 name/`arguments` 非对象 → `-32602`；旧工具 `smartcar_status` / 旧工具参数错误仍工作；标注调用不碰网关 HTTP；未注入 annotation toolkit 时保持旧 16 工具表面 |
| `AnnotationStdioSubprocessTests` | 1 | 真实子进程：预置临时数据目录（索引 + manual/code-ai 标注），`initialize` → `tools/list`（19）→ search/get/suggest/参数错误；退出码 0、stdout 仅 JSON-RPC；退出后重开库验证 suggest 未落库 |

### 6.2 `tests/test_mcp.py`（42 项，既有回归 + 最小调整）

- `ProtocolTests.test_initialize_and_tools_list`：精确名单断言改为 `list(TOOL_NAMES) + list(ANNOTATION_TOOL_NAMES)`；
  保留全部旧工具名断言，并新增新三工具在列、写工具不在列；`_server()` 为真实 Server 注入临时库标注 toolkit。
- `StdioEndToEndTests`：真实子进程命令增加 `--data-dir <临时网关目录>`；`tools/list` 断言 23 个；
  在既有采样/释放流程后新增一次 `smartcar_search_annotations` 调用（空库 `total:0`、`isError:false`），
  验证真实网关 + 真实 stdio + 共享数据目录；其余 40 项旧契约断言未削弱。
- 其余 42 项（查询/订阅/历史/授权写给/审计/释放租约）原样通过。

### 6.3 既有标注模块回归

- `tests/test_annotation_mcp.py` 40 项：`AnnotationToolkit` 定义/handler/写原型/授权/配额/候选等原样通过。
- `tests/test_annotation_source.py` 20 项（1 skipped）：源码上下文模块独立工作、未被 MCP 改变。

## 7. 未做 / 已知限制 / 风险（请勿误读为已覆盖）

1. **未做真机/真实 Edge/真实部署验证**：无串口、无板卡、无香橙派 systemd 实测、无真实网关进程 + 前端 + MCP
   联合演练；仅本地临时库、回环/演示网关、真实 stdio 子进程。
2. **MCP 只读工具与网关的连接模型**：两个进程各开一个 SQLite 连接共享同一文件；依赖 WAL/busy_timeout 与数据层
   事务。若 `data_dir` 不一致，MCP 读到的会是另一个（或新建的空）库且**不会报错**；启动日志需核对。若与网关
   同目录并发写/写入期间读，沿用数据层 `ANNOTATION_STORE_BUSY`/错误映射（本轮未做真实并发压测）。
3. **远端 Edge 不支持**：MCP 标注工具只读本地目录，不代理远端 Edge 的标注库；Host↔Edge 标注同步/权威归属未做。
4. **不提供 MCP 写标注**：`smartcar_annotate_variable` 原型保留在 `annotation_mcp.py`，但 MCP Server 永不注册；
   没有 MCP 授权文件参数；写原型无持久配额/审计（仅数据层修订），不是正式人工标注写入口。
5. **AI/模型未接**：默认 `heuristic-v1` 确定性启发式（可能误判）；无模型 API 接入/配置、无 Codex 会话联动、
   无真实 LLM、无脱敏/外发策略；`source_text` 由调用方提供，MCP 不读本地文件。未来 AI 统一走模型 API 配置。
6. **权限/配额**：没有独立只读 token/角色/scopes、审批、限流或配额系统；MCP 只读工具沿用 stdio 本地进程信任。
   普通用户人工标注的权限沿用现有网关 `require_edit`（见 HTTP 文档，不属本任务）。
7. **性能未测**：`var_key` 包装扫描最坏 O(命中总数)、大库/500+ 条分页、500k 字符候选、并发 MCP 调用、
   多客户端共享网关均未做生产基准。
8. **文档同步状态（2026-12-16 17:3x 更新）**：本任务当时只更新本文；收尾文档同步已把下列当前文档改为 19 工具/15 能力口径：
   - [`docs/后端-P2-接口说明.md`](后端-P2-接口说明.md)：工具清单已补 3 个只读标注工具、`tools/list` 23 个、写工具不注册、`health.capabilities` 15 项（含 `annotations`）、`version` 1.0.0；
   - [`docs/Codex-后端接入清单.md`](Codex-后端接入清单.md)、[`docs/README.md`](README.md)、发布说明、[HTTP 接入](变量标注HTTP接入.md) 等同步；`docs/README.md` 文档地图不再把 P2 列为“未同步 16 工具”；
   - 仍存在的旧工具数/旧能力数：只应出现在明确标注“当时/历史快照”的段落、历史设计正文，或打包产物/归档副本（`dist/` 旧副本、`_local/` 证据）；**当前源码/当前工具面以 `tools/list` 23 个与源码为准**。`docs/标注源码上下文接线.md` 中“annotation_mcp.py 是独立原型、未并入 mcp_server”的描述已同步更正为“已接入只读三工具；仍不读本地源码文件”。
9. **未修改文件（本任务当时口径；发布后现状）**：`mcp_tools.py` 包含 **20 个基础工具**定义（标注三工具在 `annotation_mcp.py`，由 `mcp_server.py` 合并，故 MCP 进程 `tools/list` 共 23 个）；`__main__.py` 未改；`app.py`/`annotation_routes.py`/`annotations.py`/`web/` 已由并行任务接线并接入人工标注 HTTP/UI（非本任务改动）；E18 固件未因标注/MCP 改动；`tests/test_annotation_mcp.py`、`tests/test_annotation_source.py` 未改。未 Git commit。

## 8. 交接摘要

- **实际接线**：`mcp_server.py` 新增 `--data-dir`/`SMARTCAR_MCP_DATA_DIR`（默认 `~/.smartcar-debug/host`），
  `main()` 启动时用 `build_annotation_toolkit(config)` 创建一次 `Store` + `VariableAnnotations` +
  `AnnotationToolkit`（只读），传给 `McpStdioServer`；`tools/list` 合并 3 个只读工具（共 23 个，20 个基础工具在前），
  `tools/call` 命中标注三工具走 `AnnotationToolkit.call_tool`，其余走原 `McpToolkit.call_tool`；退出时关闭标注库。
- **启用工具**：`smartcar_search_annotations`、`smartcar_get_annotation`、`smartcar_suggest_annotation`。
- **写工具**：`smartcar_annotate_variable` 不注册（调用 `-32602 Unknown tool`）；可选原型保留在
  `annotation_mcp.py`，不新增 MCP 授权参数/权限体系；`suggest` 不落库、不自动 upsert、不自动 force。
- **边界**：人工标注正式版走「前端 + HTTP + 网关 SQLite」，普通用户不依赖 MCP/AI；MCP 是开发者可选只读通道；
  未来 AI 统一走模型 API 配置（未实现），不依赖本地 Codex 会话；不代理远端 Edge。
- **测试证据**：`test_annotation_mcp` 40、`test_annotation_source` 20（1 skipped）、
  `test_annotation_mcp_wiring` 18、`test_mcp` 42，全部通过（见 §0 命令与耗时）。
