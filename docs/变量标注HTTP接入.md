# 变量标注 HTTP 接入（v1.0：人工标注正式版）

> 2026-12-16 ｜ SmartCarDebug-E18 ｜ 子任务 `http-router` ｜ 面向 lead、前端与后续 MCP / Codex 对接
>
> **正式发布状态（2026-12-16，1.0.0）**：本契约随网关 `smartcar_debug-1.0.0` 正式发布，Host/Edge/VS Code 共用；
> 发布产物、校验和、完整验收与未验证项见 变量标注 v1.0 发布说明，
> 安装/升级/数据保留见 [变量标注 v1.0 安装升级指南](变量标注v1.0安装升级指南.md)。接口字段与错误语义保持不变（`/api/v1`）。
>
> **v1.0 范围（本次收敛交付）：人工标注正式版，AI 完全延期。** 路由是前端人工标注的正式接口：以人工 CRUD、搜索（中文名 `query` / `tag` / `var_key` / `file` / `build_id` / `provenance`）、冲突（409）、
> `force`（前端弹窗确认后 body 发 `force:true`）、修订与恢复为核心。`/suggestions`（别名 `/suggest`）作为**可选** AI 候选能力保留并测试，但**不依赖本地 Codex 或任何模型**；当前**不属于 v1.0 主流程、不声称已上线 AI 功能**。
>
> **修订口径：** 本地可信环境、少量协作人员、功能可用、数据可靠、开发成本低。权限直接复用现有 `require_edit`；不新增独立只读 token / 角色 / scopes、不增强制二次确认令牌、
> 不新增额外 Origin/CSRF、不新增独立写入开关、不做限流配额 / 独立审计系统、不做双向同步 / 复杂离线冲突 / 完整多版本矩阵。

## 0. 本版修订摘要（相对上一版原型）

| 项 | 上一版原型 | v1.0（当前源码） |
| --- | --- | --- |
| 权限 | 写走 `require_edit`；读走 `read_principal` / `read_guard` / 回退 `require_edit`；假 auth 有 `reader` 只读角色 | **删除 `read_principal` / `read_guard` / 只读角色逻辑**；9 条路由（含 GET、revisions、suggest）统一先调用注入的 `require_edit(request)`；读端点忽略返回的 actor；401/403 原样透传 |
| actor | 非字符串转 `str`、空串/None 回落 `"local"` | **失败关闭**：必须同步返回 strip 后非空字符串；None / False / `""` / 非 `str` / awaitable → 500 `{"detail":"授权依赖未返回有效主体"}`，不碰数据库、不写库；awaitable 会被 `close()` 防 “never awaited” 告警 |
| 空更新 | `{}` 或只含 `author` / 只读字段的 patch 落到数据层，走“内容全为空” | **HTTP 层直接 422**：body 在未知字段检查后必须至少含一个可编辑业务字段；不产生空修订、不改 author；数据层合并语义不变 |
| 错误映射 | `AnnotationValidationError` **和任意 `ValueError`** 都映射 422 | **只把 `AnnotationValidationError` 映射 422**；其他 `ValueError` 走 500，响应不回显内部异常文本；busy 仍 503；非 busy `OperationalError` 仍 500 |
| `var_key` 列表过滤 | 路由按 `limit=500` 多页扫描 `search()` 后在内存过滤/去重 | **数据层原生下推**：`search(..., var_key=...)` 以参数化 `a.var_key=?` 精确过滤，与其他条件一起在排序/分页前生效；路由一次 `search()` 调用，无多页扫描 |
| COMMIT 失败 | `commit()` 在异常保护之外，失败后事务残留，后续写可能误走 SAVEPOINT 返回 200 但未持久化 | 数据层 `_write_tx` 把 `commit()` 纳入异常保护：失败先回滚，回滚再失败则废弃工作线程 companion 连接（owner/共享连接 fail-closed）；外层事务的 SAVEPOINT 语义保留（由 lead 在 `annotations.py` 修复） |
| AI 定位 | 原型阶段强调候选采纳闭环 | **人工标注优先，AI 完全延期（不属 v1.0 主流程）**；`/suggestions` 端点保留为可选纯函数能力，不落库、不依赖 Codex/模型；AI 模型 API 配置、前端采纳等归入 v1.1 |

**明确取消 / 不做（按用户最新定调）**：独立只读 token / 角色 / scopes；`force` 二次确认令牌（改为前端弹窗确认后 body 直接发 `force:true`）；额外 Origin/CSRF（直接复用现有 `require_edit` 已有校验）；独立写入开关；限流配额 / 独立审计系统；双向同步 / 复杂离线冲突 / 完整多版本矩阵。

**v1.1 延后项（不在 v1.0 交付，不要当成已上线）**：数组 / 结构体批量标注、跨固件继承、标签管理增强、导入导出 / Excel / 团队共享、波形图例、AI 模型 API 配置等。

## 1. 交付物、接线现状与边界

| 文件 | 内容 |
| --- | --- |
| [`gateway/smartcar_debug/annotation_routes.py`](../gateway/smartcar_debug/annotation_routes.py) | **已实现**：`create_annotation_router(...)` 返回 `fastapi.APIRouter`；9 条 method+path 路由（§4）；统一 `require_edit`；actor 失败关闭；错误收窄；空更新拒绝；`var_key` 原生下推适配；`force` 仅 body；AI 候选纯函数不落库 |
| [`tests/test_annotation_routes.py`](../tests/test_annotation_routes.py) | **已实现：80 项全部通过**；独立 FastAPI app + 临时 `Store` + `TestClient` + 假 auth；含 HTTP 级 COMMIT 失败恢复回归、`var_key` 原生下推 / 分页 / 并发回归；无真实串口/板卡/网络/模型 |
| [`docs/变量标注HTTP接入.md`](变量标注HTTP接入.md) | 本文件：接线、字段契约、错误映射、权限与 actor、`force`、大小上限、测试实测、未做与边界 |
| [`gateway/smartcar_debug/annotations.py`](../gateway/smartcar_debug/annotations.py) | 由 lead 并行修复：`_write_tx` 的 COMMIT 失败恢复；`search(..., var_key=None)` 原生过滤。本模块不直接写 SQL |
| `app.py` / `tests/test_annotation_integration.py` | 由并行任务 `app-wiring` 接入并维护（见下） |
| `annotation_mcp.py` / `mcp_server.py` / `tests/test_annotation_mcp_wiring.py` 等 | 由并行任务 `mcp-wiring` 接入并维护（见下） |
| `gateway/smartcar_debug/web/*` | 由并行任务 `web-ui` 接入并维护（见下） |

**主 app 接线现状（2026-12-16 14:50 左右核对当前 `app.py`；最终以当前 `app.py` 为准）**

- 最初“未接主 app / 运行中网关没有 `/api/v1/annotations*`”的状态**已被 `app-wiring` 改变**：
  - `create_app` 的 `lifespan` 在创建 `Store` 后同线程创建一次共享实例：`app.state.annotations = VariableAnnotations(store)`；
  - `require_edit` 定义之后调用 `app.include_router(create_annotation_router(require_edit=require_edit, bounded_body=bounded_body))`（不依赖 `logs_enabled`）；
  - `/api/v1/health` 的 `capabilities` 已包含 `"annotations"`。
- 真实 `create_app(Settings(...))` 的集成测试由 `app-wiring` 在 [`tests/test_annotation_integration.py`](../tests/test_annotation_integration.py) 维护（路由注册、health、CRUD、搜索、`var_key` 分页、来源覆盖/`force`、建议不落库与显式采纳、删除/修订/恢复、本机与 Edge 配对鉴权、错误 Origin 等）；本文件最后核对时实测：**25 tests，OK（unittest 17.563 s，含解释器启动约 20.6 s）**，不计入本文 §9 的 80 项。

**并行子任务边界（不要重复实现，也不要按旧文档误判）**

- **MCP**：由 `mcp-wiring` 并行接入（开发者可选只读通道；`docs/变量标注MCP接入.md` 已由该任务更新为“已接入实际 MCP Server”）。当前 `mcp_server.py` / `annotation_mcp.py` 已注册 3 个只读 / 不落库工具 `smartcar_search_annotations`、`smartcar_get_annotation`、`smartcar_suggest_annotation`（`tools/list` 共 19 个 = 旧 16 + 新 3）；可选写工具 `smartcar_annotate_variable` 不注册；共享数据目录的 `VariableAnnotations`。细节以当前 `mcp_server.py` / `annotation_mcp.py`、[`docs/变量标注MCP接入.md`](变量标注MCP接入.md) 与 `tests/test_annotation_mcp_wiring.py` 为准。
- **前端**：由 `web-ui` 并行接入 `gateway/smartcar_debug/web/`：截至本文最后核对（2026-12-16 14:48 左右），`web/annotations.js`、`web/annotations.css` 已新增并接入 `index.html` / `workbench.js`（人工标注面板：编辑/保存、409 冲突、`force` 弹窗确认后发 `force:true`、删除、修订/恢复；AI 候选采纳延期）。`docs/变量标注前端接入.md` 由该任务维护（最后核对时尚未生成）；最终以当前 `web/` 源码与该文档为准。
- **Codex**：未接入；`docs/Codex-后端接入清单.md` 未改。AI 已延期，suggest 不依赖 Codex / 本地模型 / 网络。
- **v1.1 延后项**：数组 / 结构体批量、跨固件继承、标签管理增强、导入导出 / Excel / 团队共享、波形图例、AI 模型 API 配置等（v1.0 未做，不声称已上线）。

## 2. 两项核心数据可靠性修复

### 2.1 SQLite COMMIT 失败的事务残留（`annotations.py::_write_tx`，lead 修复）

- **原问题**：`conn.commit()` 在异常保护之外；SQLite 拒绝 COMMIT 后事务仍处于打开状态。连接被复用时，下一次写因 `conn.in_transaction` 为真而走 `SAVEPOINT` 分支，`RELEASE` 不等于提交，可能返回 200 但数据未持久化；后续请求继续误用残留事务。
- **修复**：
  - `commit()` 纳入异常保护：commit 失败（或事务体抛错）时，若 `conn.in_transaction` 为真先 `rollback()`；
  - 若回滚也失败（连接状态不可信）：工作线程的 companion connection 被关闭并丢弃（下次访问重建）；owner / 共享连接标记为 broken，后续访问 fail-closed（抛 `RuntimeError` → HTTP 500），不静默复用；
  - 调用方已持有外层事务时（`conn.in_transaction` 为真进入 `_write_tx`）：仍使用 `SAVEPOINT` / `RELEASE` / `ROLLBACK TO`，最终提交归外层调用方，原语义保留；
  - 失败不产生半写记录/修订。
- **HTTP 级回归**（[`tests/test_annotation_routes.py`](../tests/test_annotation_routes.py) `CommitFailureRecoveryHttpTests`）：包装数据层使用的 `sqlite3.connect`，给新 companion connection 安装 `set_authorizer`，**只拒绝第一次** `SQLITE_TRANSACTION` 的 `COMMIT`：
  1. 首次 `PUT /{build}/{key}`（`expected_revision=0`）→ **500**（不向响应回显 "not authorized" 等内部文本）；
  2. 同 URL 重试（`expected_revision=0`）→ **200、`revision=1`、`author="local"`**（第二次 COMMIT 放行；不是 revision 2，也不是“200 但未提交”）；
  3. 恢复 `sqlite3.connect` 后用**独立** `sqlite3.connect` 校验：表里只有第二次的内容（`display_name/author/revision`）、标签表只有第二次的标签、修订表只有 `[(1, "create", "local")]`；
  4. 之后带 `expected_revision=1` 的第三次 PUT → 200、revision 2，服务继续可用。
- 数据层自身的故障注入/回滚失败/SAVEPOINT 回归在 [`tests/test_annotations.py`](../tests/test_annotations.py)（lead 维护）。

### 2.2 `var_key` 原生过滤下推（`annotations.py::search`，lead 新增；本路由适配）

- **数据层签名**：`VariableAnnotations.search(query=None, *, build_id=None, var_key=None, tag=None, file=None, provenance=None, limit=50, offset=0)`。
- `var_key` 校验沿用 `_required_key`：strip；空 / 仅空白 / 内部空白 / 控制字符 / >256 字符 → `AnnotationValidationError` → HTTP 422。
- 参数化原生条件 `a.var_key=?` 与 `build_id`、`tag`、`provenance` 条件一起进入 SQL `WHERE`；`file` / `query` 继续在读取 `idx` 元数据后过滤；所有过滤先于排序、`total` 计数与 `limit/offset` 分页，因此 `total` / `has_more` 始终精确。
- **路由 `_list_sync`** 不再有 `MAX_LIMIT` 逐页扫描、去重或内存过滤：先 `_validate_page(limit, offset)`，然后**只调用一次**
  `service.search(query, build_id=..., var_key=var_key, tag=..., file=..., provenance=..., limit=limit, offset=offset)`；`limit/offset` 原样下传。
- 孤儿标注（build 无索引或 key 不在索引）仍可被 `var_key` / `query` / `tag` 查询到（无 `file` 过滤时 `variable: null`）；带 `file` 过滤时无法命中。
- **回归覆盖**：
  - 501 条跨页：500 条其它 key + 目标落在未过滤第 2 页；`?var_key=target` 只触发**一次** `search()` 调用且 `var_key=target`、默认 `(limit=50, offset=0)` 原样下传，返回目标、`total=1`、`has_more=false`；显式 `limit=7&offset=3` 同样一次调用原样下传；再验证 `var_key + query` 单次调用组合；
  - 同一 `var_key` 跨 7 个 build：`limit=2` 分页 `offset=0/2/4`，`total=7`、页内无重复无遗漏、`has_more` 正确；`var_key + tag`、`var_key + build_id` 组合过滤与分页正确；
  - 并发写同 key：writer 线程插入 40 条同 key + 8 条种子，主线程循环 `?var_key=key&limit=500`；每轮 `total == len(items)`、`has_more=false`、build 无重复、全部匹配 key；写完后 48 条完整可见，其它 key 不混入；
  - lead 指定并发回归：writer 线程直接 `upsert` 修改同 build 其它记录/新增其它 key，主线程循环 `?var_key=target&limit=500`；每轮 `keys` 恰为 `[target]`、`total=1`、`has_more=false`、目标内容/revision/变量元数据不变、无重复无漏。

## 3. 接线方式

### 3.1 唯一接线调用

主 app 只需（且仅需）两行：

```python
from .annotation_routes import create_annotation_router

app.include_router(create_annotation_router(
    require_edit=require_edit,      # 现有闭包：本地 / 配对校验；返回 actor 字符串
    bounded_body=bounded_body,      # 现有 async bounded_body(request, maximum)
))
```

- `annotations` 省略（默认 `None`）：每个请求从 `request.app.state.annotations` 懒解析，因此可以先 `include_router`、后在 `lifespan` 里创建 `app.state.annotations = VariableAnnotations(store)`。
- **只创建一个共享 `VariableAnnotations`（绑定一个 `Store` / 一个 SQLite 文件 `gateway.sqlite3`）**，即单一权威数据源；不做同步、缓存副本或第二写入口。
- 若忘记赋值 `app.state.annotations` 或实例无效：DB 类路由返回 `500 {"detail":"标注服务未初始化"}`；suggest 不解析 DB，仍可用（若权限通过）。
- 也可直接传实例 `create_annotation_router(annotations, ...)` 或零参可调用 `create_annotation_router(lambda: app.state.annotations, ...)`（均有测试）。
- 关闭：现有 lifespan 的 `store.db.close()` 即可；`VariableAnnotations.close()` 只关当前线程 companion connection，不关 `Store.db`。
- **不自动注册**：`annotation_routes.py` 不导入 `app.py`；是否出现在运行网关由 `app.py` 的 `include_router` 决定（当前已接，见 §1，最终以当前 `app.py` 为准）。

### 3.2 `create_annotation_router` 参数（最终签名）

```python
create_annotation_router(
    annotations=None,
    *,
    require_edit,                      # 必填，无默认
    bounded_body=None,
    prefix="/api/v1/annotations",
    max_body_bytes=1024 * 1024,        # 1 MiB
    max_suggest_body_bytes=8 * 1024 * 1024,  # 8 MiB
) -> APIRouter
```

| 参数 | 默认 | 说明 |
| --- | --- | --- |
| `annotations` | `None` | `VariableAnnotations` 实例 / 零参 callable / `None` → 请求时读 `request.app.state.annotations`；解析失败或缺方法 → 500 `标注服务未初始化` |
| `require_edit` | **必填** | 现有 `app.require_edit` 风格。**所有 9 条路由**开头调用：无权时抛 `HTTPException`（401/403 原样透传）；否则必须**同步**返回 strip 后非空字符串 actor（`"local"` 或配对名）。非 callable → `TypeError`；返回非法 → 500 `授权依赖未返回有效主体` |
| `bounded_body` | `None` | 现有 async `bounded_body(request, maximum)`；省略时用本地等价实现（同样 `HTTPException(413, "上传超出限制")`） |
| `prefix` | `/api/v1/annotations` | 挂载前缀，尾部 `/` 会去掉；非 `/` 开头 → `ValueError` |
| `max_body_bytes` | `1 MiB` | PUT/POST upsert、DELETE、restore 的请求体字节上限（JSON 解析前生效）；非正整数或 bool → `ValueError` |
| `max_suggest_body_bytes` | `8 MiB` | POST `/suggestions` \| `/suggest` 的请求体字节上限；非正整数或 bool → `ValueError` |

- 已删除 `read_principal`、`read_guard`：传入会直接 `TypeError: unexpected keyword argument`（有测试锁定），不再有只读策略分支。
- `require_edit` 必填且无默认放行实现：不显式注入现有权限，router 无法构造（`TypeError`）；**没有独立写入开关**——接入后读写直接可用，由现有 `require_edit` 决定谁可访问。

## 4. 路由总览（9 条 method+path）

`router.routes` 共 **9 条 method+path**（6 个路径；`PUT`/`POST` upsert 互为别名，`/suggestions` 与 `/suggest` 互为别名）。默认前缀 `/api/v1/annotations`。

| # | 方法 | 路径（省略默认前缀） | 权限 | 成功 | 说明 |
| --- | --- | --- | --- | --- | --- |
| 1 | GET | `/api/v1/annotations` | `require_edit`（读；忽略 actor） | 200 `search()` envelope | 列表/搜索：`build_id` / `var_key` / `tag` / `file` / `query`(=`q`) / `provenance` / `limit=50` / `offset=0` |
| 2 | GET | `/{build_id}/{var_key}` | `require_edit`（读；忽略 actor） | 200 record | 不存在 → 404 `{"detail":"标注不存在"}` |
| 3 | PUT | `/{build_id}/{var_key}` | `require_edit` | 200 record | 新建/合并更新；`expected_revision` / `force` 仅 body；空 patch 422 |
| 4 | POST | `/{build_id}/{var_key}` | `require_edit` | 200 record | **PUT 的 upsert 别名**（不存在创建、存在合并更新，不是另一个创建语义） |
| 5 | DELETE | `/{build_id}/{var_key}` | `require_edit` | 200 `{"deleted":bool,"build_id":...,"var_key":...}` | query 或 body 的 `expected_revision`；不存在返回 `deleted:false` |
| 6 | GET | `/{build_id}/{var_key}/revisions` | `require_edit`（读；忽略 actor） | 200 `{"items":[entry...]}` | 追加式修订日志，新→旧；从未标注 → `items: []` |
| 7 | POST | `/{build_id}/{var_key}/restore` | `require_edit` | 200 record（新 revision） | body `revision`(必填) / `expected_revision` / `force` |
| 8 | POST | `/suggestions` | `require_edit`（不写库） | 200 candidate envelope | body `{"var": {...}, "source_text": "..."}`；纯函数，无 DB / 文件读取 / 模型；**可选能力，当前阶段可延期** |
| 9 | POST | `/suggest` | `require_edit`（同上） | 同 #8 | **`/suggestions` 的别名**（同一 handler，响应相同） |

> 集合路径无尾斜杠；带尾斜杠由 Starlette/FastAPI 307 重定向（非契约重点）。FastAPI 在进入 handler 前先做 query/path 类型解析（如 `limit=abc` → FastAPI 原生 422 数组 detail），之后才执行 `require_edit` 与业务校验。

## 5. 字段与请求/响应契约

所有 annotation record 字段、校验、默认值、归一化均直接来自 `annotations.py`，HTTP 层不另造字段名。

### 5.1 Annotation record（`RECORD_KEYS`，14 个）

`build_id`, `var_key`, `display_name`, `description`, `unit`, `range`, `enum_labels`, `tags`, `provenance`, `confidence`, `author`, `created_at`, `updated_at`, `revision`

| 字段 | 类型 / 取值 | 说明 |
| --- | --- | --- |
| `build_id` | 非空字符串，≤128，无空白/控制字符 | 构建隔离键；写操作取路径参数 |
| `var_key` | 非空字符串，≤256，无空白/控制字符 | 建议用索引的 32-hex key；写操作取路径参数；列表过滤同样校验 |
| `display_name` / `description` / `unit` | string 或 null；≤256 / ≤4000 / ≤64 | 空白视为 null；`description` 允许多行 |
| `range` | `{"min"?: number, "max"?: number}` 或 null | 仅显示/期望范围，**不是写入安全范围或授权**；min≤max；有限数字；`null` 清除 |
| `enum_labels` | `{原始值: 标签}`，≤256 项 | 键 ≤64（字符串/整数，无空白），标签非空 ≤128；`{}` 清除 |
| `tags` | string[]，≤32 个，每个 ≤64 | 去重（casefold）、空白归一化；`[]` 清空 |
| `provenance` | `manual` / `code-ai` / `imported` | 新建默认 `manual`、更新黏性；覆盖规则见 §6.4 |
| `confidence` | 0–1 有限数字或 null | `code-ai` 必须保留/提供 0–1；切换 provenance 未显式给时数据层清空 |
| `author` | string≤128 或 null | **HTTP 写入时总是 actor**（`"local"` / 配对名）；body 的 `author` 被忽略 |
| `created_at` / `updated_at` | epoch 毫秒 int | 服务端管理；body 回传被忽略 |
| `revision` | ≥1 的 int | 服务端管理；每次写（create/update/restore）递增，delete 后重建继续单调 |

GET 一条示例：

```json
{
  "build_id": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
  "var_key": "11111111111111111111111111111111",
  "display_name": "左轮实际速度",
  "description": "左侧编码器测量的实际轮速，车辆前进为正",
  "unit": "m/s",
  "range": {"min": -5, "max": 5},
  "enum_labels": {"0": "IDLE", "1": "RUN"},
  "tags": ["速度", "左轮", "编码器"],
  "provenance": "manual",
  "confidence": null,
  "author": "local",
  "created_at": 1700000000000,
  "updated_at": 1700000000000,
  "revision": 1
}
```

### 5.2 `GET /api/v1/annotations`

| 参数 | 类型 | 说明 |
| --- | --- | --- |
| `build_id` | string，可选 | 只返回该构建；空串/非法 → 422（请省略参数） |
| `var_key` | string，可选 | **数据层原生精确过滤**：strip 后精确匹配；空/仅空白/含内部空白/控制字符/>256 → 422 |
| `tag` | string，可选 | 精确标签、大小写不敏感、空白归一化；子串不算；“CAN” 命中 “can”；空串 → 422 |
| `file` | string，可选 | 对索引中项目相对路径做**大小写不敏感子串**匹配；`\` 与 `/` 等价；**只读 `idx` 元数据，不访问文件系统**；空串 → 422 |
| `query` | string，可选 | 自由文本（≤1000 字符）：对 var_key、display_name、description、unit、tags、enum 标签及索引元数据 name/file/type/scope 做大小写不敏感子串匹配（CJK 也支持有序子序列）；空白分词 AND |
| `q` | string，可选 | `query` 的别名；同时提供且不同 → 422；相同则接受 |
| `provenance` | string，可选 | `manual` / `code-ai` / `imported`；其他 → 422 |
| `limit` | int，默认 50 | 1–500；越界/非整数 → 422 |
| `offset` | int，默认 0 | ≥0；负数 → 422 |

响应 = `VariableAnnotations.search()` 的 envelope，字段完全一致：

```json
{
  "items": [
    {
      "annotation": {"...": "完整 record（14 字段）"},
      "variable": {"key": "...", "name": "speed_left", "file": "control/speed_control.c",
                   "type_name": "float", "scope": "global", "line": 1}
    }
  ],
  "total": 1, "limit": 50, "offset": 0, "has_more": false
}
```

- `variable` 来自 `idx` 的只读变量元数据；孤儿标注仍会出现在无 `file` 过滤的结果里，`variable: null`；带 `file` 过滤时无法命中。
- 排序：`updated_at DESC, build_id ASC, var_key ASC`（数据层 `_ORDER`）。
- `var_key` 为原生过滤，**不做路由层扫描**；`total`/`has_more` 是过滤后完整结果集的口径（见 §2.2）。
- 只读、不写任何表；不改 `idx`/`state`；`file` 是字符串比较，不是路径读取，不构成路径穿越面。
- 空结果：`{"items": [], "total": 0, "limit": 50, "offset": 0, "has_more": false}`。

### 5.3 `GET /api/v1/annotations/{build_id}/{var_key}`

- 200：完整 record。
- 不存在：`404 {"detail":"标注不存在"}`。
- `build_id` / `var_key` 校验沿用数据层（超长、空白、控制字符 → 422）。
- 读端点同样先调用 `require_edit`，但忽略其返回的 actor，不会修改 author。

### 5.4 `PUT` / `POST /api/v1/annotations/{build_id}/{var_key}` — upsert

**PUT 与 POST 完全相同**：不存在则创建，存在则**合并更新**（只改 body 里出现的字段）。成功固定 **200**（创建/更新都返回新 record；是否新建看 `revision == 1` 或写前 GET）。

body 是 JSON 对象，允许的键：

| 键 | 说明 |
| --- | --- |
| `display_name`, `description`, `unit`, `range`, `enum_labels`, `tags`, `provenance`, `confidence` | **可编辑业务字段**（8 个）；只有出现的字段会变；`null` / `[]` / `{}` 表示清空（清到全空会被拒，见下） |
| `author` | 接受但**忽略**；服务端写 actor |
| `created_at`, `updated_at`, `revision` | 接受但**忽略**（与数据层一致，方便 GET→PUT 回传；也可省略） |
| `build_id`, `var_key` | 可省略（取路径）；若提供必须与路径**一致**，不一致 → 422；`null`/非法 → 422 |
| `expected_revision` | 可选，非负 int 或 null（缺省/null = 不校验）。`0` = 必须尚不存在；`n>0` = 当前 revision 必须为 n |
| `force` | 可选 bool，默认 `False`；只认 body；query 串里的 `force` 被忽略；字符串 `"true"` / `1` → 422 |

处理顺序与关键规则（由测试锁定）：

1. **鉴权先行**：`require_edit` → 401/403 透传或 actor 失败 500；随后解析路径、读取 body（受 `max_body_bytes` 限制，超限 413）、JSON 校验（空/非法/非对象 → 422）。
2. **未知字段检查**：未知顶层字段 → `422 {"detail":"未知字段：..."}`（按键名排序，如 `未知字段：a、z`）。
3. **空更新拒绝**（紧接未知字段检查之后）：body 必须至少包含一个可编辑业务字段（上表 8 个之一）。以下都 → **422**，detail 为
   `至少提供一个可编辑字段：display_name、description、unit、range、enum_labels、tags、provenance、confidence`：
   - `{}`；
   - 仅 `author`；
   - 仅只读字段 `created_at` / `updated_at` / `revision`；
   - 仅 `expected_revision` / `force`；
   - 仅回显 `build_id` / `var_key`；
   - 上述元数据字段的任意组合。
   这些请求**不会调用数据层**：不产生空修订、不改 `updated_at`、不改 `author`（已有标注由 alice 创建时，空 patch 后 author 仍为 alice、revision 不变；不存在的 key 也不会建行）。
4. **路径键一致性**：body 的 `build_id` / `var_key` 与路径不一致 → 422。
5. **数据层校验/合并**：
   - 局部合并：`{"unit": "km/h", "expected_revision": 1}` 保留其他字段；`null` 清空可选文本/range，`[]` 清空 tags，`{}` 清空 enum_labels；
   - 业务字段**存在**但最终所有内容为空（例如 `{"display_name": "   "}`，或在已有标注上把最后的 `display_name`/`description`/`unit`/`range`/`enum_labels`/`tags` 全清空）→ 数据层 `422 {"detail":"标注内容不能全为空；如需移除标注请调用 delete()"}`，旧记录不变、不增修订；“清空全部”必须走 DELETE；
   - 新建默认 `provenance: "manual"`；`code-ai` 必须有 0–1 的 `confidence`，否则 422；
   - `created_at` 不变、`updated_at = 当前时间`、`revision` 单调 +1；`expected_revision` 不符 → 409（见 §7/§8）；事务失败不产生半写（§2.1）；
   - 来源覆盖规则见 §6.4；`force:true` 仅绕过来源保护，不绕过字段校验 / 乐观锁 / 空更新检查；
   - 切换 provenance 且未显式给 `confidence`：数据层清空旧值（不把旧来源的置信度误归到新来源）。
6. 请求体读取上限 `max_body_bytes`（默认 1 MiB）；超限 413。

请求示例：

```json
{
  "display_name": "左轮实际速度",
  "description": "左侧编码器测量的实际轮速，车辆前进为正",
  "unit": "m/s",
  "range": {"min": -5, "max": 5},
  "enum_labels": {},
  "tags": ["速度", "左轮", "编码器"],
  "provenance": "manual",
  "expected_revision": 0,
  "force": false
}
```

### 5.5 `DELETE /api/v1/annotations/{build_id}/{var_key}`

- `expected_revision` 可放 **query** 或 **JSON body**（或两者一致）；缺省/null = 不校验；两处都非 null 且不同 → `422 {"detail":"expected_revision 在查询参数与请求体中不一致"}`。
- DELETE body 仅允许 `expected_revision`、`author`（`author` 被忽略，actor 取 `require_edit`）；未知字段/非 JSON/非对象 → 422；空 body 允许。**空更新拒绝只针对 PUT/POST upsert**：`{"author": "mallory"}` 作为 DELETE body 仍合法（无锁删除）。
- 成功固定 **200**：`{"deleted": true, "build_id": "...", "var_key": "..."}`。
- **幂等**：标注本来不存在（且 `expected_revision` 为 null/0）→ 200 `{"deleted": false, ...}`，不写修订、不报错。
- 不存在但 `expected_revision=1` → 409 `revision_mismatch`，`existing: null`（当前版本视为 0）。
- 当前存在但 `expected_revision` 过期 → 409，`existing` 是当前 record；不删除。
- 只删除当前标注行 + 标签索引行 + 追加一条 `delete` 修订；**不动 `idx` / `state` / 变量本身**。
- 删除后 GET → 404；GET revisions → 仍可读历史（含 `delete` 条目，snapshot 是被删内容）；重建/restore 的 revision 在 tombstone 之后继续单调。例如 create r1 → delete r2：修订表保留 `[(2,"delete"),(1,"create")]`，重复 DELETE（`deleted:false`）不新增条目。

### 5.6 `GET /api/v1/annotations/{build_id}/{var_key}/revisions`

- 200 `{"items": [entry, ...]}`，最新在前（`revision DESC`）。
- 每条 entry 恰好 5 个键：`revision`(int)、`action`（`create`/`update`/`delete`/`restore`）、`snapshot`（该动作产生的 record；`delete` 的 snapshot 是最后有效内容）、`actor`（string 或 null）、`recorded_at`（epoch ms）。
- 从未标注过的 key → 200 `{"items": []}`（不是 404）。
- 已删除的标注仍可读 revisions；当前是否存在用 GET 单条（404）判断。
- 同样先调用 `require_edit`，读端点忽略 actor。

### 5.7 `POST /api/v1/annotations/{build_id}/{var_key}/restore`

body（JSON 对象；仅这些键 + 被忽略的 `author`）：

| 键 | 必填 | 说明 |
| --- | --- | --- |
| `revision` | 是 | 要恢复到的**正向**历史 revision，正整数（非 int/bool 或 ≤0 → 422；缺失 → 422 `缺少 revision`） |
| `expected_revision` | 否 | 对**当前**行的乐观锁（已删除/不存在时当前版本视为 0，传 `0` 可重建）；非负 int 或 null |
| `force` | 否 | bool，默认 `False`；body-only，query 的 `force` 忽略 |
| `author` | 否 | 接受但忽略；新 record/revision 的 actor 取 `require_edit` |

处理顺序与结果：

1. 鉴权（`require_edit`）→ 路径校验 → body 结构/类型/未知字段 → 422。
2. 读 revisions 历史定位目标：**找不到该正向 revision → `404 {"detail":"找不到修订版本：N"}`**（数据层对未知目标抛校验异常；HTTP 层按约定把“未知目标”归为 404，其余校验仍 422）。
3. 目标条目 `action == "delete"`（tombstone）→ `422 {"detail":"不能恢复到删除版本；如需删除标注请调用 delete()"}`。
4. 调数据层 `restore(...)`：`expected_revision` 不符 → 409 `revision_mismatch`（`existing` 当前行或 null）；目标 provenance 受保护且 `force` 非 true → 409 `provenance_protected`（`existing` 当前行）。
5. 成功 200：**新 record**（新 revision、新 `updated_at`；内容来自目标 snapshot，包括 provenance/confidence；`author` 用本次 actor；`created_at` 保留当前行的值，若当前行不存在则为当前时间）；日志追加 `restore` 条目，历史不删。

- 回滚到旧 `manual` / 任意来源→manual 通常不需 force；当前是 `manual` 而要恢复成 `code-ai`/`imported`，或当前 `imported` 恢复成 `code-ai`，须 body `force: true`（前端弹窗确认后发送）。
- 删除后恢复：当前不存在时 `expected_revision` 用 `0`；成功后 revision 延续 tombstone 之后（如 r1..r3 delete → restore r1 = r4）。
- 过期 `expected_revision` → 409 且不写；不自动 force 重试。

### 5.8 `POST /api/v1/annotations/suggestions`（别名 `/suggest`）— 可选 AI 候选，不落库

> **定位：人工标注优先，AI 完全延期。** 该端点保留为可选能力（纯函数、确定性启发式、无模型依赖）；前端采纳交互与 Codex 接入可延期。当前人工系统的核心不依赖它。

body 仅允许两个键（其他如 `provider` / `build_id` / `path` → 422 `未知字段：...`）：

```json
{
  "var": {
    "key": "11111111111111111111111111111111",
    "name": "speed_left",
    "file": "control/speed_control.c",
    "type_name": "float",
    "line": 3,
    "build_id": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
  },
  "source_text": "// 左轮实际速度\n// 单位: m/s\n// 范围: -5~5\nfloat speed_left = 0.0f;\n"
}
```

响应 200 = `suggest_from_source(var, source_text)` 的 envelope（与模块级纯函数逐字段相等）：

```json
{
  "build_id": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
  "var_key": "11111111111111111111111111111111",
  "var": {"key": "...", "name": "speed_left", "file": "control/speed_control.c",
          "type_name": "float", "scope": null, "unit": null, "line": 3},
  "generator": "heuristic-v1",
  "provenance": "code-ai",
  "persisted": false,
  "requires_confirmation": true,
  "candidates": [
    {
      "fields": {"unit": "m/s", "range": {"min": -5, "max": 5}, "tags": ["speed", "left"]},
      "confidence": 0.75,
      "field_confidence": {"unit": 0.75, "range": 0.7, "tags": 0.35},
      "evidence": ["...", "..."],
      "notes": "内置启发式规则 heuristic-v1，不调用外部模型；仅作候选，需人工确认。"
    }
  ],
  "warnings": ["候选只是推断，不是事实；未写入数据库。必须由人工确认并显式调用 upsert 后才会保存。"]
}
```

边界与保证：

- **不落库是结构性的**：路由调用的是 `annotations.py` 的**模块级纯函数** `suggest_from_source`（内置 `heuristic_provider`，`provider=None`），**不解析、不接触 `VariableAnnotations` 实例**。测试中未设置 `app.state.annotations` 时 suggest 仍 200，而 DB 路由 500；调用前后 4 张表行数、`idx`/`state` 不变，`GET` 仍 404。`persisted:false` / `requires_confirmation:true` / `warnings` 原样透传。
- **不依赖 Codex / 模型 / 网络 / 文件系统**：只分析调用方传入的 `source_text`；`var` 只是元数据，`file` 不打开；无路径参数、无文件 API；`source_text` 里的 SQL/路径文本只作为纯文本。
- **无自定义 provider**：body 不接受 `provider`，HTTP 无法注入外部模型/可调用对象。
- **`source_text` 限制**：必须是 string；**> 500,000 字符 → 422**（`source_text 超过 500000 字符限制`）；body 字节上限 `max_suggest_body_bytes` 默认 **8 MiB**，超限在 JSON 解析前 **413**（见 §8）；缺 `source_text`/非 string → 422。
- **`var` 只暴露规范化字段**：响应 `var` 固定为 `key/name/file/type_name/scope/unit/line`；`password`、`path`、额外字段、`build_id` 不会原样回显或传给适配器；`var` 需含 `name` 或 `key`。
- **候选只含可写内容字段**（`display_name/description/unit/range/enum_labels/tags`），不含 `provenance/author/confidence` 等。
- **简单采纳（可选，由前端在启用 AI 时实现；当前 AI 延期）**：人工在界面上点击“采纳”后，由前端把 `candidates[i].fields` + `provenance:"code-ai"` + `confidence` 通过 `PUT/POST /{build}/{key}` 显式提交；若当前是 `manual`，先 409 `provenance_protected` → 前端弹窗确认 → 重发带 `force:true`。服务端不自动采纳、不自动 force、无采纳令牌。当前阶段人工标注面板不依赖该流程。
- 该路由与其它 POST 一样先 `require_edit`；计算在 `run_in_threadpool` 中执行，不阻塞事件循环；500k 字符扫描有界。

## 6. 权限、actor 与 `force`

### 6.1 统一 `require_edit`

- **全部 9 条路由**（GET 列表、GET 单条、GET revisions、PUT、POST upsert、DELETE、restore、suggestions、suggest）在 handler 开头调用注入的 `require_edit(request)`：
  - 本地调用（现有 `require_edit` 返回 `"local"`）：读/写全部允许；
  - 配对客户端（现有 `require_edit` 返回配对名，如 `"alice"`）：读/写全部允许，写入的 `author`/`actor` 为配对名；
  - 未配对 / 跨源 / 未知角色：`require_edit` 抛 403 → 返回其原始 `HTTPException`，不读 body、不碰数据库；`unauthorized` 假角色抛 401 同样原样透传；
  - 读端点也调用同一个 `require_edit`，但**忽略其返回的 actor**（不借读请求改 author/actor）。
- 不再有 `read_principal`、`read_guard`、只读角色或独立只读 token；不再有“只读上线”的旁路开关。若确需暂时禁止访问，由现有鉴权层决定（不属于本路由范围）。
- 现有 app 的 `require_edit` 自身保留原有的本机/配对与 Origin 行为；本模块**不新增额外 Origin/CSRF 层**，也不改写其抛出的状态码/detail。
- 测试：local 与 alice 各自走完 9 条路由完整读写闭环（建议→创建→更新→POST→列表→单条→revisions→restore→DELETE，校验 author/actor 全为对应主体）；anonymous 对全部 9 条路由 403 且表/修订/记录/idx 不变；unauthorized 与自定义 `HTTPException` 对全部 9 条路由原样透传；读端点逐次调用 `require_edit` 且忽略 actor。

### 6.2 actor 失败关闭

`require_edit` 必须**同步**返回 strip 后非空字符串。以下情况一律 **500** `{"detail":"授权依赖未返回有效主体"}`（模块常量 `INVALID_ACTOR_DETAIL`），在读/写任何数据库之前发生，不写库：

- `None`、`False`、`True`、`0`、`123`、`""`、`"   "`、`b"local"`、`["local"]`、`{"actor": "local"}`、任意其它对象；
- `async def` 依赖（返回未 await 的 coroutine）或任何 awaitable：先调用其 `close()`（若存在），避免 "coroutine was never awaited" 告警，再 500；测试用 `warnings.catch_warnings` 断言无告警、并用自定义 awaitable 断言 `close()` 被调用；
- 非法返回值对全部 9 条路由生效（GET/revisions/suggest 也 500）；已有数据在换回合法 `require_edit` 后仍可读。

合法返回值如 `"local"`、`"alice"`、`"  alice  "` → 存储/日志中使用 strip 后的 `"local"` / `"alice"`。`require_edit` 自身抛出 `ValueError` 属内部错误 → 500（见 §7）。

### 6.3 `force` 与前端确认

- `force` 只认 JSON body 的布尔值（PUT/POST upsert、restore）；默认 `False`；query 串 `?force=true` 被忽略；`"true"` / `1` 等 → 422 `force 必须是布尔值`（restore 同）。
- **交互约定**：前端在收到 409 `provenance_protected` 后弹出**简单确认弹窗**，用户确认后重新发送同一请求并在 body 中带 `"force": true`。**不设额外确认令牌 / nonce / 二次鉴权**；`force` 仅绕过来源覆盖保护，不绕过乐观锁、字段校验、空更新检查。
- 路由不会自动设置 force、不会自动重试、不会在 suggest 中生成/返回 force；Codex/MCP/模型不得自动设置（当前 AI 延期，人工操作由前端保证）。
- 建议 UI 展示 409 的 `existing` 与覆盖后果后再让用户确认。

### 6.4 来源覆盖规则（数据层；HTTP 透传）

| 当前 \ 写入来源 | `manual` | `code-ai` | `imported` |
| --- | --- | --- | --- |
| 无（新建） | 允许 | 允许（需 confidence） | 允许 |
| `manual` | 允许 | 需 `force` | 需 `force` |
| `code-ai` | 允许 | 允许（需 confidence） | 允许 |
| `imported` | 允许 | 需 `force` | 允许 |

## 7. 错误映射

所有业务错误均为 JSON；`detail` 为中文、可直接展示给用户；机器判断用 HTTP 状态 + `code`（409/503）。**仅 `AnnotationValidationError` 映射 422；其他 `ValueError` 不再映射 422。**

| HTTP | 触发 | 响应体 |
| --- | --- | --- |
| 200 | 成功（upsert 创建/更新、delete 幂等 false、restore 新 revision、suggest） | 见 §5 |
| 401 / 403 | 注入的 `require_edit` 抛出的 `HTTPException` 原样透传（先于 body 读取与数据层校验） | `{"detail": "..."}`（由注入依赖决定；如 `当前连接只允许查看` / `未认证`） |
| 404 | GET 当前标注不存在；restore 的目标 revision 不存在 | `{"detail":"标注不存在"}` / `{"detail":"找不到修订版本：N"}` |
| 409 | 乐观锁不符 / 来源覆盖保护 | `{"detail":..., "code": "revision_mismatch"\|"provenance_protected", "existing": record\|null}` |
| 413 | 请求体超过 `bounded_body` 上限（注入实现或默认），即超过 `max_body_bytes` / `max_suggest_body_bytes` | `{"detail":"上传超出限制"}` |
| 422 | **仅** `AnnotationValidationError`：字段/参数/body 结构/未知字段/空更新/内容全空/源文本超 500k/`var_key` 等非法；以及 FastAPI 自带的 query/path 类型校验失败（数组 detail） | 业务校验：`{"detail":"..."}`；FastAPI 原生：`{"detail":[{...}]}` |
| 500 | 未配置/无效 annotations 实例：`{"detail":"标注服务未初始化"}`；`require_edit` 返回非法 actor：`{"detail":"授权依赖未返回有效主体"}`；**普通 `ValueError`**（含 `require_edit`、`bounded_body` 或数据层抛出的非校验 `ValueError`）；`RuntimeError`（schema 损坏、事务回滚失败后的 fail-closed 等）；非 busy 的 `sqlite3.OperationalError`；其他未预期异常 | 显式 JSON（前两种）或 FastAPI/Starlette 默认 500（纯文本 `Internal Server Error`，**不回显内部异常文本**） |
| 503 | `sqlite3.OperationalError` 且是 lock/busy（`database is locked` / `database table is locked` 等；或 `sqlite_errorcode` 低 8 位为 5/6） | `{"detail":"标注库繁忙，请稍后重试", "code":"busy"}` |
| 405 等 | FastAPI/Starlette 原生 | 原生 |

409 示例（顶层 `detail` + `code` + `existing`，不包在 `detail` 里）：

```json
{
  "detail": "标注已被其他操作修改：期望版本 1，当前版本 2；请重新加载后再保存",
  "code": "revision_mismatch",
  "existing": {"build_id": "…", "var_key": "…", "revision": 2, "…": "…"}
}
```

```json
{
  "detail": "当前是人工标注（manual），AI 推断不能自动覆盖；如确需覆盖请由用户确认后传 force=true",
  "code": "provenance_protected",
  "existing": {"build_id": "…", "var_key": "…", "provenance": "manual", "revision": 2, "…": "…"}
}
```

其他状态示例：

```json
{"detail": "标注不存在"}
{"detail": "找不到修订版本：99"}
{"detail": "至少提供一个可编辑字段：display_name、description、unit、range、enum_labels、tags、provenance、confidence"}
{"detail": "标注内容不能全为空；如需移除标注请调用 delete()"}
{"detail": "未知字段：bogus"}
{"detail": "不能恢复到删除版本；如需删除标注请调用 delete()"}
{"detail": "标注库繁忙，请稍后重试", "code": "busy"}
{"detail": "上传超出限制"}
{"detail": "标注服务未初始化"}
{"detail": "授权依赖未返回有效主体"}
```

顺序/边界说明：

- FastAPI 在进入 handler 前先做 query/path 类型解析（`limit=abc` → 422 数组 detail），这类 422 先于 `require_edit`；进入函数后的鉴权与业务校验按 handler 顺序执行（鉴权 → 路径校验 → body 读取/JSON → 未知字段 → 空更新检查 → 路径键一致性 → 数据层）。
- restore：body 校验 → 目标 revision 存在性（404）→ tombstone（422）→ 数据层 `expected_revision`/覆盖保护（409）。过期 `expected_revision` + 不存在的目标会先返回 404。
- restore 未知目标裁决为 404 是本 HTTP 层相对数据层异常表的明确差异（数据层抛校验异常，原设计映射 422）；tombstone 仍 422。
- `GET revisions` 对从未标注过的 key 返回 200 `items: []`（不是 404）。
- busy 判断只针对锁/忙；`no such table`、`disk I/O error` 等 `OperationalError` → 500，不会误报 503。
- 普通 `ValueError` 未被吞成 422：由数据层、`require_edit`、`bounded_body` 抛出的普通 `ValueError` 均 500，响应不含异常文本；`AnnotationValidationError`（`ValueError` 子类）仍 422，且故障解除后服务正常。

## 8. 大小限制、安全与资源

| 项 | 限制 / 行为 |
| --- | --- |
| upsert / DELETE / restore 请求体 | `max_body_bytes` 默认 **1 MiB**（1,048,576 B）；在 JSON 解析前由 `bounded_body` 流式计数，超限 413。**1 MiB 是独立传输限制**：可覆盖常规最大合法字段（约 **678 KB**：如 256 项 `enum_labels` 键 ≤64/标签 ≤128 + 32 个 tags + 4000 字符 description 等，按非 BMP 字符 JSON 转义最坏 12 字节/字符估算）；**不承诺**任意空白填充或超长数字表达等非典型 body。 |
| suggest 请求体 | `max_suggest_body_bytes` 默认 **8 MiB**（8,388,608 B）；`source_text` 上限 500,000 字符，非 BMP 字符经 `\uXXXX\uXXXX`（代理对）转义最坏 **12 字节/字符** → 6,000,000 B，加 `var` 描述符后 8 MiB 足够；超限 413。 |
| `source_text` | string，≤500,000 字符；超限 422。缺失/非 string → 422 |
| 搜索 `query`/`q` | ≤1000 字符（数据层）；`limit` 1–500；`offset` ≥0 |
| 路径 / 查询 key | `build_id` ≤128、`var_key` ≤256；仅非空白/控制字符；`var_key` 建议 32-hex（含 `/` 的 key 无法走两段路径；数据层本身允许无空白的其它字符） |
| 注入 | 本模块不拼任何 SQL；全部通过 `annotations.py` 的参数化语句（`var_key` 为原生 `a.var_key=?` 绑定值）。`query`/`tag`/`file`/`var_key`/path 只作为绑定值或内存比较（SQL 注入串测试惰性；SQL 风格标签按字面存储） |
| 路径穿越 / 文件读取 | 模块不接受文件路径、不打开文件；`file` 仅匹配 `idx` 中项目相对路径字符串；suggest 的 `var.file` 仅作为元数据/证据文本，不读盘 |
| 密钥/敏感字段 | suggest 的 `var` 只回显白名单 7 个字段；额外 `password`/`path` 等不进入 envelope/证据；`source_text` 原样参与候选推断并可能在 `evidence` 中引用片段——不要发送不愿进入响应的源码/密钥 |
| 请求体 JSON | 必须是非空 JSON 对象；空/非法/数组/null → 422；未知字段拒绝（upsert/restore/delete/suggest 各自白名单）；PUT/POST upsert 另需至少一个可编辑业务字段 |
| 并发 | DB 调用经 `run_in_threadpool`（不阻塞事件循环；data layer 的 RLock + BEGIN IMMEDIATE 串行化写；companion connection 按线程懒建）；busy 超时映射 503。测试：两线程同时 PUT 同 `expected_revision` → 1×200 + 1×409；COMMIT 首次被拒 → 500 后重试为 revision 1；`var_key` 读写并发快照一致/不混入/不重复 |
| 不做 | 无限流配额、无独立审计系统/导出、无加密/脱敏新机制、无独立只读 token/角色、无强制确认令牌、无额外 Origin/CSRF、无双向同步/离线冲突/多版本矩阵；沿用现有网关部署边界与日志 |

## 9. 测试

文件：[`tests/test_annotation_routes.py`](../tests/test_annotation_routes.py)。只用 `unittest`（测试环境未安装 pytest；这些是标准 `unittest.TestCase`）。

```powershell
$py = "D:\work\SmartCarDebug-E18\_local\orangepi\venv-pc-test\Scripts\python.exe"
# 仅路由测试（详细）：
& $py -m unittest tests.test_annotation_routes -v
# 仅看汇总：
& $py -m unittest tests.test_annotation_routes
```

**实测结果（2026-12-16，本机实际运行）**

- `tests.test_annotation_routes`：**80 tests，OK**；最近一次（最终收尾运行）unittest 计时 **21.274 s**（含解释器启动约 24.1 s；多次运行 20.9–21.3 s）。
- 与数据层 `tests.test_annotations`（57 tests）一起：**137 tests，OK**；unittest 计时 **27.954 s**（含解释器启动约 30.3 s）。
- 并行任务的真实 app 集成测试 `tests.test_annotation_integration`（`app-wiring` 维护，不计入 80 项）：**25 tests，OK**；unittest 计时 **17.563 s**（含解释器启动约 20.6 s）。
- 环境：Python 3.12.14 / SQLite 3.53.1 / FastAPI 0.168.1 / Starlette 1.10.0 / httpx 0.29.0 / pydantic 2.14.4（`_local/orangepi/venv-pc-test`；`requirements-verified.txt` 未改）。
- 每个测试：`tempfile.TemporaryDirectory()` + 临时 `Store`（文件型 SQLite，`idx` 用测试索引、`state` 保留既有值）+ 独立 `FastAPI()` + `TestClient(raise_server_exceptions=False)`；不接触真实数据目录、串口、网络、E18、MCP/Codex 或模型。
- auth 是 `make_auth()` 假依赖（与 `app.require_edit` 同调用形状，用 `X-Test-Role` 选 `local` / `alice` / `anonymous` / `unauthorized`）；不经过真实配对 token/TLS/Origin。`bounded_body` 的两种路径（默认回退实现、注入 spy）都测。

| 测试类 | 数量 | 覆盖 |
| --- | --- | --- |
| `ListAndSearchHttpTests` | 15 | 空 envelope；分页/排序/默认 limit；中文 query 命中显示名/描述/标签/枚举/单位与 AND；tag 大小写/空白/provenance；build 隔离；file（索引元数据、大小写、反斜杠、孤儿 `variable:null`）；`var_key` 过滤 + 组合 + 分页 + 非法值 422；**501 条跨页原生下推（单次 search、参数下传）**；同 key 跨 build 分页无重复、组合过滤；并发写同 key 快照一致；**并发写同 build 其它 key 时结果恒为 `[target]`**；`q`/`query` 别名冲突；参数校验 422；孤儿查询；读端点不写表 |
| `UpsertHttpTests` | 17 | PUT 新建/完整字段/GET 一致/idx+state 不变；POST 别名；局部合并与显式清空、清空全部被拒；GET record 回传 + 只读字段忽略；author 取 actor（alice/local）；路径 vs body 键一致；未知字段；**空 patch（`{}`/仅 author/只读/expected_revision/force/路径键，PUT+POST，新建+已有）422 且不增修订、不改 author**；业务字段存在但内容全空 422；13 组校验 422；JSON 形态 422；413 上限；409 `revision_mismatch` + `existing`；`expected_revision=0` 冲突；force 仅显式 body（query/false/字符串/true）；来源覆盖矩阵；非法路径 key |
| `DeleteHttpTests` | 7 | query revision 删除 + 幂等 + idx/state 保留 + 修订记录；body revision + author 忽略；无锁删除（含仅 author body）；过期/0 revision 409 + existing；query/body 冲突 422；未知字段/非法 body/非对象；不存在幂等 false / `expected_revision=1` 409 existing null |
| `RevisionRestoreHttpTests` | 9 | 修订 envelope/顺序/快照/actor；删除+重建后日志保留与单调；restore 回滚内容（新 revision、快照、actor、继续向前恢复）；受保护来源需 force（无 force 409、query force 忽略、错误类型 422、force+actor 成功）；删除后 restore 重建 revision 4、过期 expected 409；tombstone 422；未知目标 404；10 组 restore 校验 422 + JSON 形态；过期 expected 409 |
| `SuggestHttpTests` | 9 | envelope/纯函数一致/候选字段与警告/四表+idx+state 不变/GET 404；`/suggest` 别名一致；无证据空候选；500k+ 字符 422、小 body 上限 413 且正常小请求可用；9 组校验 422 + JSON 形态；`var` 敏感字段不回显；无 state 时 suggest 可用 + 懒挂 state 后 DB 可用；anonymous 403 + 候选不自动采纳 + 显式 code-ai upsert 采纳；source_text 含 SQL/路径文本惰性 |
| `AuthAndPermissionTests` | 7 | **local 与 alice 各自全 9 条路由读写闭环**（author/actor 全链路）；读端点调用 `require_edit` 且忽略 actor；actor strip；**anonymous 全 9 条路由 403 且不写库**；**unauthorized 401 全 9 条透传**；注入 `HTTPException`（401/403，含读）原样透传；restore/delete author=actor（body mallory 忽略） |
| `ActorFailClosedTests` | 4 | 11 种非法返回值（None/False/True/空串/空白/0/int/bytes/list/dict/object）→ 500 `授权依赖未返回有效主体` 且不写库；非法 actor 拦截全部 9 条路由且已有数据/修订不变；`async def` 依赖关闭 coroutine、无 "never awaited" 告警；自定义 awaitable 被 `close()` 一次/请求并 500 |
| `ErrorMappingAndInjectionTests` | 8 | busy（locked/table locked）→ 503 + `code:"busy"` 且恢复；非 busy OperationalError/RuntimeError → 500（不伪装 503/4xx）；**普通 `ValueError`（search/upsert/require_edit/bounded_body）→ 500 且不回显内部文本**，`AnnotationValidationError` 仍 422；缺 state 500 + 懒挂载；callable/无效实例；工厂参数 TypeError/ValueError、旧 `read_principal`/`read_guard` 参数被拒、上限常量（8 MiB ≥ 12×500k+64KiB）、prefix；注入 bounded_body 生效（4096/16384）及 413 透传；SQL 注入串惰性 + SQL 风格标签按字面存储 |
| `CommitFailureRecoveryHttpTests` | 1 | **HTTP 级 COMMIT 失败恢复**：authorizer 仅拒第一次 COMMIT → 首次 PUT 500（不回显内部文本）→ 重试同 URL `expected_revision=0` → 200/revision 1/author local → 独立 sqlite3 连接校验仅第二次内容、修订 `[(1,"create","local")]`、标签仅第二次 → 后续 revision 2 正常 |
| `ConcurrencyPersistenceAndSurfaceTests` | 3 | 路由表面（9 条 method+path、默认前缀、别名）；两线程同时 PUT 同 expected_revision → [200,409]、existing=winner、修订 [2,1]；第二个 Store/VariableAnnotations/router 读写同一 SQLite（模拟重启）并与第一个实例互见 |

**数据可靠性重点对应**

- **数据不丢失**：COMMIT 失败 500 后重试 revision 1、独立连接仅见已提交数据；跨 Store/实例持久化；删除后历史保留、恢复延续 revision；事务提交前失败不产生半写。
- **错误覆盖**：来源覆盖矩阵 `manual`/`code-ai`/`imported` + `force` 仅 body；409 返回 `existing`；`expected_revision` 乐观锁（含并发 PUT 一胜一负）；空 patch 与全空清除不会偷偷改 author/增修订。
- **重复**：DELETE 幂等；重复 POST 创建/更新语义明确；`var_key` 同 key 跨 build 分页无重复、并发写入下结果唯一且不混入其它 key；`expected_revision=0` 重复创建 409。
- **损坏**：非 busy `OperationalError`/`RuntimeError` → 500 不伪装 4xx/503；普通 `ValueError` 不再被误判 422；非法 JSON/非对象/未知字段/路径键/空更新 422；SQL 注入串与 SQL 风格标签惰性；COMMIT 失败后连接状态自愈而不污染后续写。

**未覆盖 / 不声称覆盖（本文件 80 项范围内）**：真实 `app.py` 接线与真实 `require_edit`/配对 token/TLS/Origin（由 `app-wiring` 的 `tests/test_annotation_integration.py` 覆盖，不计入 80 项）；MCP 工具（`mcp-wiring` 的 `tests/test_annotation_mcp_wiring.py`）；前端浏览器交互（`web-ui`，以 `docs/变量标注前端接入.md` 的手工/自动验证为准）；Codex；真实 LLM provider；跨进程并发（仅同进程两个 Store 连接与多线程）；生产速率限制/审计导出；v1.1 延后项（数组/结构体批量、跨固件继承、标签管理增强、导入导出/Excel/团队共享、波形图例、AI 模型 API 配置）。

清理注意：Windows 上 TestClient/anyio 线程留下的 SQLite companion connection 需 `gc.collect()` 后才释放临时文件；测试夹具在 `TemporaryDirectory.cleanup` 之前关闭 client、`Store.db` 并 `gc.collect()`（80 项实测通过）。COMMIT 失败测试在恢复全局 `sqlite3.connect` 之后才创建独立校验连接。

## 10. 与早期审计 / 原型的差异、未做与边界

| 项 | 本版 | 说明 |
| --- | --- | --- |
| 读权限 | 全部路由统一 `require_edit` | 取消 `read_principal` / `read_guard` / 只读角色 / 独立只读 token；本地与配对均可读写，未配对 403 |
| actor | 失败关闭 500 | 不再把 None/空串静默当 `"local"`，不把 awaitable/对象强转字符串 |
| `force` | 仅 body bool；前端弹窗确认后发 `force:true` | 无强制二次确认令牌/nonce；query force 忽略；不自动 force/重试 |
| 额外 Origin/CSRF | 不新增 | 直接复用现有 `require_edit` 已有的本机/配对/Origin 行为 |
| 独立写入开关 | 取消 | 接入后读写直接可用；是否可访问由现有 `require_edit` 决定 |
| 限流配额 / 独立审计 | 不做 | 沿用现有网关边界与日志 |
| 双向同步 / 离线冲突 / 多版本矩阵 | 不做 | 单一权威 SQLite（每网关一个 `Store` / `gateway.sqlite3`）；不与 Host/Edge 互相同步或合并 |
| 列表 `var_key` 过滤 | 数据层原生下推 | 不再 O(N) 多页扫描；`total`/`has_more`/分页精确 |
| 空更新 | HTTP 422 拒绝 | 仅元数据/`{}` 不落数据层；业务字段存在但内容全空仍走数据层 422 |
| 错误映射 | 仅 `AnnotationValidationError` → 422 | 普通 `ValueError` 走 500，不回显内部文本 |
| AI 候选 | 可选 / 延期 | `/suggestions`、`/suggest` 保留且已测试：纯函数、不落库、无模型/Codex 依赖；人工标注系统不依赖 AI；简单采纳由前端在启用时显式 PUT（覆盖 manual 时弹窗确认后 `force:true`） |
| suggest 路径 / upsert 方法 | `/suggestions` 与 `/suggest` 并存；`PUT` 与 `POST` 都是 upsert | 同一 handler、同响应；创建统一 200 |
| 列表查询参数 | `query` 与 `q` 都接受 | 不同值 → 422；相同则接受 |
| restore 未知目标 | 404 | 数据层抛校验异常；tombstone 仍 422；见 §7 |
| 从未标注的 revisions | 200 `{"items":[]}` | 与数据层 `revisions()` 一致；历史 append-only；已删除仍有历史 |
| 含 `/` 的 `var_key` | 无法经两段路径寻址 | 数据层允许任意无空白 key；路径方案限制，建议 32-hex |
| 默认未预期 500 | 纯文本 `Internal Server Error` | 不回显内部异常文本；显式 500（state/actor）为 JSON `{"detail":...}` |
| v1.1 延后项 | 数组 / 结构体批量、跨固件继承、标签管理增强、导入导出 / Excel / 团队共享、波形图例、AI 模型 API 配置 | v1.0 未交付、不声称已上线；另行安排 |

**未做 / 并行项（最终以当前源码为准）**

1. **Codex**：未接入，未改 `docs/Codex-后端接入清单.md`；AI 已延期。
2. **MCP**：由 `mcp-wiring` 接入并已更新 `docs/变量标注MCP接入.md`（状态：已接入实际 MCP Server；`tools/list` 共 19 个 = 旧 16 + 只读 3；写工具不注册；共享数据目录 `VariableAnnotations`）；以当前源码、该文档与 `tests/test_annotation_mcp_wiring.py` 为准。MCP 是开发者可选只读通道，v1.0 人工标注不依赖它。
3. **前端**：由 `web-ui` 接入 `gateway/smartcar_debug/web/`（截至 14:48 左右已新增 `annotations.js` / `annotations.css` 并接入 `index.html` / `workbench.js`；人工标注优先：保存/冲突/force 弹窗/删除/修订恢复；AI 采纳延期）；以当前 `web/` 源码、`docs/变量标注前端接入.md`（如已生成）及其验证为准。
4. **v1.1 延后项（v1.0 未做，不声称已上线）**：数组 / 结构体批量、跨固件继承、标签管理增强、导入导出 / Excel / 团队共享、波形图例、AI 模型 API 配置等。
5. **不做**：独立只读 token/角色/scopes、force 令牌、额外 Origin/CSRF、独立写入开关、限流配额/独立审计系统、双向同步/复杂离线冲突/完整多版本矩阵、服务端按 `build_id/var_key` 读取源码或接模型。
6. **主 app 现状**：`app.py` 已由 `app-wiring` 接线（截至 2026-12-16 14:50 左右核对）；若后续有调整，以当前 `app.py` 与 `tests/test_annotation_integration.py` 为准。

## 11. 快速自检清单（接线/联调时）

- [ ] `GET /api/v1/annotations` 不再 404，返回 `items/total/limit/offset/has_more`；`health.capabilities` 含 `"annotations"`。
- [ ] 本机或已配对请求：读/写均 200；未配对/跨源：全部 9 条路由 403；`author`/`actor` 始终是 `"local"` 或配对名，body 的 `author` 不生效；读请求不改 author。
- [ ] PUT 新建（`expected_revision:0`）→ 200、revision 1；同 revision 再改 → 409，`code:"revision_mismatch"` + `existing` 最新。
- [ ] `code-ai` 覆盖 `manual` 不带 force → 409 `provenance_protected`；前端弹窗确认后 body 带 `force:true` → 200；query `?force=true` 仍 409。
- [ ] 空 patch（`{}`、仅 `author`、仅 `expected_revision`/只读字段）→ 422 `至少提供一个可编辑字段…`，不增修订、不改 author；`{"display_name": "   "}` → 422 `标注内容不能全为空…`。
- [ ] DELETE 后 GET 404、idx/变量仍在、revisions 仍可读；restore 旧 revision → 新 revision；删除后 restore 用 `expected_revision:0`。
- [ ] `GET ?var_key=...&limit=...` 正确处理跨 build 精确匹配、组合过滤与分页；`total`/`has_more` 与过滤后集合一致；501 条场景只调用一次 `search()`。
- [ ] COMMIT 被拒时首次 PUT → 500；重试（`expected_revision:0`）→ 200、revision 1；独立连接只看到第二次内容与一条 `create` 修订。
- [ ] 普通 `ValueError` → 500 且响应不含内部异常文本；`require_edit` 返回 None/空串/对象/async → 500 `授权依赖未返回有效主体` 且不写库；`AnnotationValidationError` → 422。
- [ ] suggest（可选）前后标注表/修订表行数不变、GET 仍 404；`persisted:false` / `requires_confirmation:true`；`source_text` 超 500k → 422；8 MiB 足够容纳最坏非 BMP 转义（6,000,000 B）。
- [ ] 并行回归：`tests.test_annotation_routes` 80 项、`tests.test_annotations` 57 项（合计 137）保持全绿；真实 app 接线走 `tests/test_annotation_integration.py`（核对时 25 项通过），MCP 走 `tests/test_annotation_mcp_wiring.py`。
- [ ] v1.0 不包含：数组/结构体批量、跨固件继承、导入导出/Excel/团队共享、波形图例、AI 模型 API 配置（v1.1 延后项，勿按已上线验收）。
