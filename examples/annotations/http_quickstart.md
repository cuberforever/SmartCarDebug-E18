# 变量标注 HTTP 快速上手（v1.0 人工标注）

2026-12-16 ｜ SmartCarDebug-E18 ｜ 面向手工联调、Codex/脚本调用方、前端之外的 HTTP 调用方

> **范围**：v1.0 以**人工标注**为主：创建 / 读取 / 中文搜索 / 编辑 / 冲突 409 / `force` 弹窗确认语义 / 修订历史 / 删除 / 恢复。
> 普通用户通过[工作台前端](../../docs/变量标注前端接入.md)或本文件的 HTTP 示例即可使用，**不需要 Codex、MCP 或任何模型**。
> AI 候选（`POST /api/v1/annotations/suggestions`）是**可选**的保留接口（内置确定性启发式，不落库、不调用模型），不属于 v1.0 主流程；
> AI 模型 API 配置、跨固件继承、数组/结构体批量、导入导出/Excel/团队共享、波形图例等均 **v1.1 延后**（见 §10）。
> 完整字段/错误/边界契约以 [变量标注 HTTP 接入](../../docs/变量标注HTTP接入.md) 与当前源码为准。

> **正式发布包（v1.0.0，2026-12-16）**：以下 §0 的 `PYTHONPATH="$PWD\gateway"` 用于源码检出/开发；
> 使用正式 wheel（`dist/release-v1.0.0/smartcar_debug-1.0.0-py3-none-any.whl`）时先安装到独立环境，
> 再直接运行 `python -m smartcar_debug ...`。安装/升级/校验步骤见
> [变量标注 v1.0 安装升级指南](../../docs/变量标注v1.0安装升级指南.md)，发布验收见
> 变量标注 v1.0 发布说明。本轮接口/字段/示例与发布的 1.0.0 保持一致。

## 0. 准备一个可丢弃的本地网关

默认监听 `127.0.0.1:8765`（`settings.py`：`listen="127.0.0.1"`、`port=8765`）。本机回环调用不需要 Bearer；
直连已配对的 Edge 时所有请求都要 `https://<EDGE_IP>:8765` + `Authorization: Bearer <TOKEN>`（此时 `author` 为配对名）。
**不要把下面的实验指向真实/生产 `data_dir`**；另开一个临时目录和端口（如 `18965`）：

```powershell
# 在仓库根目录；python 用你的解释器路径（例如 $py = 'C:\...\Python314\python.exe'）
$env:PYTHONPATH = "$PWD\gateway"
$tmp = Join-Path $env:TEMP 'smartcar-annotations-demo'
python -m smartcar_debug --mode host --demo --no-browser --port 18965 --data-dir $tmp
# 另开一个终端做下面的请求；结束时回到该终端按 Ctrl+C，再到上面终端删除临时目录即可
```

- 若网关已在 `8765` 运行，直接复用它即可：把下面 `$Base` 改成 `http://127.0.0.1:8765/api/v1`（或你实际的端口/主机）。
  注意已有数据库里的演示标注可能非空；要完全对照本文件，请用新的 `--data-dir`。
- 本文件所有示例在 **Windows PowerShell 5.1（`powershell.exe`）与 `curl.exe`** 下实际跑通（临时 `data_dir` + 临时回环端口 `18966`，2026-12-16）。
  若把示例保存为 `.ps1` 文件，请用 **UTF-8 with BOM**（Windows PowerShell 5.1 对无 BOM 的 UTF-8 脚本按 ANSI 读取，中文会乱码）；直接粘贴到控制台无此问题。
- `curl.exe` 是 Windows 10/11 自带命令；下面的 PowerShell 函数内部就是调用它，因此中文请求体始终以 UTF-8 字节发送，响应按 UTF-8 解码。

### 0.1 选一个 `(build_id, var_key)`

标注按 `(build_id, var_key)` 保存，`build_id ≤128`、`var_key ≤256`（去空白、无内部空白/控制字符；路径里的 `/` 无法寻址，索引 key 是 32 位 hex）。
可先用只读索引接口选一个真实变量（`--demo` 两个设备索引的示例值固定）：

```powershell
$Base  = 'http://127.0.0.1:18965/api/v1'   # 换成你的网关；默认 8765 时为 http://127.0.0.1:8765/api/v1
$idx   = Invoke-RestMethod "$Base/indexes"
$first = $idx | Select-Object -First 1
$doc   = Invoke-RestMethod "$Base/indexes/$($first.digest)"
$Build = $doc.build_id
$Key   = ($doc.variables | Where-Object { $_.name -eq 'speed' }).key
"build=$Build key=$Key"
# --demo 实际值：build=97dcbfe10e3ad7ac477f8b2d02616b39  key=fd589be1a31876ba71c30a891aa3ef77
```

> 也可以标注任意不在索引里的 `(build_id, var_key)`（孤儿标注）；此时列表/搜索里 `variable` 为 `null`，其余读写照常。
> `variable` 只是从只读索引 `idx` 取出的元数据（`name/file/type_name/scope/line`），不参与写入校验。

### 0.2 一个最小请求函数（处理非 2xx 与中文）

```powershell
$Tmp  = Join-Path $env:TEMP 'smartcar-ann-http'   # 仅放临时请求/响应文件
New-Item -ItemType Directory -Force -Path $Tmp | Out-Null
$Utf8 = New-Object System.Text.UTF8Encoding($false)

function Invoke-AnnotationApi {
  param([string]$Method, [string]$Path, $Body = $null)
  $reqFile = Join-Path $Tmp 'request.json'
  $resFile = Join-Path $Tmp 'response.json'
  $curlArgs = @('-sS', '-X', $Method, "$Base$Path", '-o', $resFile, '-w', '%{http_code}')
  if ($null -ne $Body) {
    [IO.File]::WriteAllText($reqFile, ($Body | ConvertTo-Json -Depth 8 -Compress), $Utf8)
    $curlArgs += @('-H', 'Content-Type: application/json; charset=utf-8', '--data-binary', "@$reqFile")
  }
  $status = [int](& curl.exe @curlArgs)     # 不加 -f：409/422 也正常返回状态码与 JSON
  $raw = [IO.File]::ReadAllText($resFile, $Utf8)
  $json = if ($raw) { $raw | ConvertFrom-Json } else { $null }
  [pscustomobject]@{ Status = $status; Raw = $raw; Json = $json }
}
```

- 写请求 `Content-Type: application/json; charset=utf-8`，body 是 JSON 对象。
- 读/写**全部**路由都先调用现有 `require_edit`：本机回环或已配对客户端可读可写；未配对/跨源 → `403`；没有独立只读 token/角色/只读开关。`author` 一律取认证主体（本机 `"local"`，配对为配对名），body 里的 `author` 会被忽略。
- 返回的 `Status` 是 HTTP 状态码；`Json` 是解析后的响应。失败响应形如 `{"detail":"中文说明"}`；409 额外带顶层 `code` 与 `existing`（见 §6、§7）。

## 1. 探测：能力位 + 空列表

```powershell
# 1a) health.capabilities 含 "annotations"（共 15 项）
$h = Invoke-AnnotationApi -Method GET -Path '/health'
$h.Json.capabilities.Count            # 15
$h.Json.capabilities -contains 'annotations'   # True

# 1b) 列表探测；空库返回 200 空 envelope（不是 404）
$r = Invoke-AnnotationApi -Method GET -Path '/annotations?limit=1'
$r.Status   # 200
$r.Raw      # {"items":[],"total":0,"limit":1,"offset":0,"has_more":false}
```

- 旧部署/未接线：`GET /annotations...` 为 404/405；`capabilities` 里没有 `"annotations"`。**`capabilities` 只是提示**，以列表实际 200 且含 `items/total/limit/offset/has_more` 为准。
- 403 → 检查是否本机回环 / 已配对 Bearer / Origin；500 `{"detail":"标注服务未初始化"}` → 网关异常，不是“无标注”。

## 2. 新建（`expected_revision: 0`）

`PUT` 与 `POST` 都是 upsert（同 handler；创建/更新都固定返回 **200**，不返回 201）。
新建时带 `"expected_revision": 0` 表示“必须尚不存在”，可避免并发重复创建。

```powershell
$r = Invoke-AnnotationApi -Method PUT -Path "/annotations/$Build/$Key" -Body @{
  display_name = '左轮实际速度'
  description  = '左侧编码器测量的实际轮速，车辆前进为正'
  unit         = 'm/s'
  range        = @{ min = -5; max = 5 }
  enum_labels  = @{ '0' = 'IDLE'; '1' = 'RUN' }
  tags         = @('速度', '左轮', '编码器')
  expected_revision = 0
}
$r.Status                 # 200
$r.Json.revision          # 1
$r.Json.provenance        # manual（不传时默认 manual）
$r.Json.author            # local（本机；body 里的 author 会被忽略）
$r.Json.display_name      # 左轮实际速度
```

返回的 record 是完整 14 字段：`build_id, var_key, display_name, description, unit, range, enum_labels, tags, provenance, confidence, author, created_at, updated_at, revision`。

- `range` 只是**显示/期望范围**（`min`/`max` 可只给一个、有限数字、`min ≤ max`），**不是参数写入安全限值或授权**。
- `description` 可多行（≤4000 字符）；`display_name ≤256`、`unit ≤64`；`tags ≤32` 个且每个 ≤64（去重/空白归一）；`enum_labels ≤256` 项（键 ≤64、标签非空 ≤128）。
- 再次 `PUT` 同一 key 且 `expected_revision: 0` → 409 `revision_mismatch`（当前已存在）；并发下只有一个创建成功。
- body 只允许白名单字段；`author`、`created_at`、`updated_at`、`revision` 可回传但被忽略；`build_id`/`var_key` 若写进 body 必须与路径一致；未知字段 → 422 `未知字段：...`。

## 3. 读取与中文搜索

```powershell
# 3a) 单条：当前 record；不存在 → 404 {"detail":"标注不存在"}
$r = Invoke-AnnotationApi -Method GET -Path "/annotations/$Build/$Key"
$r.Status; $r.Json.display_name; $r.Json.tags -join ','; $r.Json.revision

# 3b) 中文名 / 描述 / 标签等自由文本搜索（query，等价别名 q）
$r = Invoke-AnnotationApi -Method GET -Path "/annotations?query=$([uri]::EscapeDataString('速度'))&build_id=$Build"
$r.Json.total                              # 1
$r.Json.items[0].annotation.display_name   # 左轮实际速度
$r.Json.items[0].variable.name             # speed   （索引元数据，只读）
$r.Json.items[0].variable.file             # demo.c

# 3c) 精确按 var_key 过滤（原生 SQL 下推，total/has_more 精确）+ 精确 tag
$r = Invoke-AnnotationApi -Method GET -Path "/annotations?var_key=$Key&tag=$([uri]::EscapeDataString('左轮'))"
$r.Json.total                              # 1
$r.Json.has_more                           # False
```

搜索参数（`GET /api/v1/annotations`）：

| 参数 | 说明 |
| --- | --- |
| `query` / `q` | 自由文本 ≤1000 字符；空白分词后 **AND**；大小写不敏感；匹配 `var_key/display_name/description/unit/tags/enum_labels` 以及索引元数据 `name/file/type_name/scope`；中文词还支持按顺序子序列匹配（如“左轮速度”命中“左轮实际速度”）。同时给 `query` 与 `q` 且不同 → 422 |
| `build_id` | 精确构建过滤 |
| `var_key` | **精确**过滤（不是子串；原生参数化 SQL 条件，在排序/计数/分页前生效）；空串/含空白/超 256 → 422 |
| `tag` | 精确标签（大小写不敏感、内部空白归一），“CAN”命中“can”，不是子串 |
| `file` | 索引中项目相对路径的**子串**匹配（`/` 与 `\` 等价、忽略前导 `./`、大小写不敏感）；只对 `idx` 中存在且 key 命中的变量生效，孤儿标注带 `file` 时被排除 |
| `provenance` | `manual` / `code-ai` / `imported` |
| `limit` / `offset` | `limit` 1–500（默认 50）；`offset` ≥0；越界/非法 → 422 |

- 响应：`{"items":[{"annotation": record, "variable": {...}|null}], "total": n, "limit": l, "offset": o, "has_more": bool}`；排序 `updated_at DESC, build_id ASC, var_key ASC`。
- 只读；不会修改 `idx`/`state`/任何标注表。
- 中文查询参数必须 URL 编码：PowerShell 用 `[uri]::EscapeDataString('速度')`；`curl.exe` 用 `--data-urlencode 'query=速度'`。

## 4. 编辑（带当前 `revision`）

局部更新：只提交要改的字段；未出现的字段保留原值（`null`/`[]`/`{}` 才是显式清空）。
把刚读到/保存后的 `revision` 放入 `expected_revision`。

```powershell
$r = Invoke-AnnotationApi -Method PUT -Path "/annotations/$Build/$Key" -Body @{
  unit  = 'km/h'
  tags  = @('速度', '左轮', '编码器', '人工校正')
  expected_revision = 1
}
$r.Status             # 200
$r.Json.revision      # 2
$r.Json.unit          # km/h
$r.Json.display_name  # 左轮实际速度（未提交的字段保留）
$r.Json.provenance    # manual（不传时沿用旧来源）
```

- `provenance` 具有黏性：不传则沿用旧值；新建默认 `manual`。`code-ai` 必须带 0–1 的 `confidence`（否则 422）；切换 provenance 且未显式给 `confidence`/`author` 时，数据层会清空旧来源的对应值。
- 不产生空修订：body 至少要有一个可编辑业务字段（`display_name/description/unit/range/enum_labels/tags/provenance/confidence`）；只带 `expected_revision`、`force`、`author` 或只读字段的 patch → 422 `至少提供一个可编辑字段：...`；把内容字段全部清空 → 422 `标注内容不能全为空；如需移除标注请调用 delete()`（旧记录不变）。
- 省略 `expected_revision` 表示不校验（后写覆盖前写）；**客户端应始终显式带**。
- `expected_revision` 类型必须是非负整数（或 `null`）；`"1"`、`true`、负数 → 422。

## 5. 409 冲突：`revision_mismatch`

用过期版本（当前已是 `revision=2`，却仍发 `expected_revision=1`）：

```powershell
$r = Invoke-AnnotationApi -Method PUT -Path "/annotations/$Build/$Key" -Body @{
  unit = 'm/s'; expected_revision = 1
}
$r.Status                 # 409
$r.Json.code              # revision_mismatch
$r.Json.detail            # 标注已被其他操作修改：期望版本 1，当前版本 2；请重新加载后再保存
$r.Json.existing.revision # 2（当前最新 record，可直接用来刷新界面）
```

- 新建时 `expected_revision: 0` 但已存在 → 409，`detail` 为 `期望新建标注（版本 0），但当前已存在版本 N；请重新加载后再保存`。
- 客户端动作：用 `existing` 或重新 `GET /annotations/{build_id}/{var_key}`（推荐同时刷新 `revisions`）刷新界面，**让用户重新确认后再以新 `expected_revision` 保存**；不要自动用旧 revision 重试。
- 409 响应形状：`{"detail": "...", "code": "revision_mismatch"|"provenance_protected", "existing": record|null}`（`code`/`existing` 在顶层，不在 `detail` 里）。它**不是** workspace 版本冲突，不要 `GET /workspace` 或刷新设备令牌。

## 6. 受保护来源与 `force`（前端弹窗确认后由 body 显式发送）

v1.0 人工标注保存为 `manual`，人工覆盖任何来源都**不需要** `force`。`force` 只用于**受保护覆盖**：
当前行是 `manual` 时写入 `code-ai`/`imported`，或当前是 `imported` 时写入 `code-ai`，或恢复到这类受保护旧版本。
**普通人工流程不会触发**；保留它是为了 API 契约与将来 AI/导入（v1.1）以及可选 suggest 候选采纳。

```powershell
# 6a) 非 force 的 code-ai 覆盖 manual → 409 provenance_protected
$r = Invoke-AnnotationApi -Method PUT -Path "/annotations/$Build/$Key" -Body @{
  display_name = '左轮实际速度（AI 候选）'; provenance = 'code-ai'; confidence = 0.8
  expected_revision = 2
}
$r.Status                  # 409
$r.Json.code               # provenance_protected
$r.Json.detail             # 当前是人工标注（manual），AI 推断不能自动覆盖；如确需覆盖请由用户确认后传 force=true
$r.Json.existing.revision  # 2

# 6b) 用户在弹窗里明确确认后，同一请求 body 加 "force": true 重发
$r = Invoke-AnnotationApi -Method PUT -Path "/annotations/$Build/$Key" -Body @{
  display_name = '左轮实际速度（AI 候选）'; provenance = 'code-ai'; confidence = 0.8
  expected_revision = 2; force = $true
}
$r.Status             # 200
$r.Json.revision      # 3
$r.Json.provenance    # code-ai
$r.Json.confidence    # 0.8
$r.Json.author        # local
```

- `force` 只认 **JSON body 的布尔值**，默认 `false`；查询串 `?force=true` 被忽略；`"true"`/`1` → 422 `force 必须是布尔值`。
- **没有额外确认令牌/nonce/二次鉴权**；服务端无法验证“用户真的点了确认”，这由前端/调用方保证：收到 409 `provenance_protected` 后展示 `existing` 与覆盖后果，用户点确认（工作台用 `window.confirm`）后**才**把 `force: true` 放进 body 重发。禁止自动 force、自动重试 force、在 MCP/模型输出里自动设置 force。
- `force` 只绕过来源覆盖保护，不绕过乐观锁/字段校验/空更新检查：`force:true` + 过期 `expected_revision` 仍 409 `revision_mismatch`。

| 当前 \ 写入来源 | `manual` | `code-ai` | `imported` |
| --- | --- | --- | --- |
| 无（新建） | 允许 | 允许（需 `confidence`） | 允许 |
| `manual` | 允许 | 需 `force` | 需 `force` |
| `code-ai` | 允许 | 允许（需 `confidence`） | 允许 |
| `imported` | 允许 | 需 `force` | 允许 |

## 7. 修订历史

每次成功写入（`create` / `update` / `delete` / `restore`）追加一条修订；历史只追加、不删除。

```powershell
$r = Invoke-AnnotationApi -Method GET -Path "/annotations/$Build/$Key/revisions"
$r.Status                                  # 200
$r.Json.items.Count                        # 3（create r1、update r2、update r3）
$r.Json.items | ForEach-Object { "$($_.revision) $($_.action) $($_.snapshot.provenance) actor=$($_.actor)" }
# 3 update code-ai actor=local
# 2 update manual actor=local
# 1 create manual actor=local
```

- 响应 `{"items":[{revision, action, snapshot, actor, recorded_at}, ...]}`，**最新在前**（`revision DESC`）。
- `snapshot` 是该动作产生的完整 record（`delete` 的 snapshot 是被删前的最后内容，其内部 `revision` 是 live revision）。
- 从未标注过的 key → 200 `{"items":[]}`（不是 404）；删除后仍可读历史（含 `delete` 条目）。

## 8. 删除

```powershell
# 8a) 带当前 revision（query 或 body 均可）→ 只删标注与标签索引，不动变量/索引/其它数据
$r = Invoke-AnnotationApi -Method DELETE -Path "/annotations/$Build/${Key}?expected_revision=3"
$r.Status           # 200
$r.Json.deleted     # True
$r.Json.build_id    # 97dcbfe...
$r.Json.var_key     # fd589be...

# 8b) 删除后：单条 404；变量仍在索引；列表不再出现；revisions 保留新增的 delete 记录
$r = Invoke-AnnotationApi -Method GET -Path "/annotations/$Build/$Key"
$r.Status           # 404
$r.Json.detail      # 标注不存在
$r = Invoke-AnnotationApi -Method GET -Path "/annotations/$Build/$Key/revisions"
$r.Json.items.Count # 4（最新：revision=4 action=delete）
$r.Json.items[0].revision; $r.Json.items[0].action   # 4 delete
```

- `DELETE` 的 `expected_revision` 可放 query 或 JSON body（body 仅允许 `expected_revision`、`author`；`author` 被忽略）；两处都非空且不同 → 422 `expected_revision 在查询参数与请求体中不一致`；缺省 = 不校验。
- 幂等：标注本来不存在（且无锁或 `expected_revision:0`）→ 200 `{"deleted":false,...}`，不写修订、不报错；不存在但 `expected_revision=1` → 409 `revision_mismatch`，`existing: null`；存在但版本过期 → 409，`existing` 为当前 record。
- 删除记录（tombstone）本身不能再被恢复成内容；要清掉当前标注请用 `DELETE`。
- ⚠️ PowerShell 字符串里 `$Key?expected_revision=...` 会把 `?expected_revision` 当成变量名的一部分！带查询串时写成 `${Key}?expected_revision=3`（本文件已这样写）或把整个 URL 放在单引号里拼接。

## 9. 恢复（restore）

删除后当前不存在，`expected_revision` 用 `0`；`revision` 是**目标历史修订号**（正整数）。

```powershell
# 恢复到第 1 版（manual 内容）：内容来自 revision=1 的快照；生成新的 revision（不重置编号）
$r = Invoke-AnnotationApi -Method POST -Path "/annotations/$Build/$Key/restore" -Body @{
  revision = 1; expected_revision = 0
}
$r.Status              # 200
$r.Json.revision       # 5（在 delete r4 之后继续单调；不是 1）
$r.Json.provenance     # manual
$r.Json.unit           # m/s（来自 r1 快照）
$r.Json.display_name   # 左轮实际速度
$r.Json.author         # local（本次 actor）
# 当前行不存在时 created_at 取当前时间；若当前行存在则保留原 created_at

$r = Invoke-AnnotationApi -Method GET -Path "/annotations/$Build/$Key/revisions"
$r.Json.items.Count    # 5：5 restore / 4 delete / 3 update / 2 update / 1 create
```

- 成功 → 200 新 record（新 `revision`、新 `updated_at`；内容来自目标 snapshot，含 `provenance`/`confidence`）；追加一条 `restore` 修订，历史全部保留。
- 目标 revision 不存在 → 404 `{"detail":"找不到修订版本：N"}`（注意：restore 先查目标再校验乐观锁，过期 `expected_revision` + 不存在目标会先 404）。
- 目标是 `delete` 记录 → 422 `{"detail":"不能恢复到删除版本；如需删除标注请调用 delete()"}`。
- `expected_revision` 不符 → 409 `revision_mismatch`；当前 `manual` 而要恢复成 `code-ai`/`imported`（或当前 `imported` 恢复成 `code-ai`）→ 409 `provenance_protected`，**用户弹窗确认后**再带 `force:true` 重发（同 §6）。
- body 仅允许 `revision`（必填）、`expected_revision`、`force`、`author`（忽略）；未知字段/类型错误 → 422。

## 10. 可选：AI 候选（`suggestions`，v1.0 不属主流程）

> **当前范围说明**：AI 完全延期。`POST /api/v1/annotations/suggestions`（别名 `/suggest`）保留为**可选**纯函数接口：
> 内置确定性 `heuristic-v1`，只分析调用方给的 `source_text`；**不读写数据库、不读本地文件、不发网络请求、不调用任何模型**；
> 返回 `persisted:false`、`requires_confirmation:true`，**绝不会自动保存**。前端默认折叠的“AI 候选（可选次要功能）”区域与 MCP 的 `smartcar_suggest_annotation` 使用它；
> 普通人工标注不需要本接口，AI 模型 API 配置 / Codex 集成 / 自动采纳归入 v1.1。

```powershell
# 10a) 生成候选（只返回候选；不落库）
$Source = "// 左轮实际速度`n// 单位: m/s`n// 范围: -5~5`nunsigned speed = 0;`n"
$r = Invoke-AnnotationApi -Method POST -Path '/annotations/suggestions' -Body @{
  var = @{ key = $Key; name = 'speed'; file = 'demo.c'; type_name = 'unsigned'; line = 4; build_id = $Build }
  source_text = $Source
}
$r.Status                              # 200
$r.Json.persisted                      # False
$r.Json.requires_confirmation          # True
$r.Json.generator                      # heuristic-v1
$r.Json.candidates[0].fields           # unit=m/s; range=min -5/max 5; tags=speed
$r.Json.candidates[0].confidence       # 0.75
$r.Json.candidates[0].evidence         # 证据文本（不可信文本，仅展示）

# 此时当前记录仍是 revision 5 / manual；GET 不会看到候选
$r = Invoke-AnnotationApi -Method GET -Path "/annotations/$Build/$Key"
$r.Json.revision; $r.Json.provenance   # 5 manual

# 10b) 人工点“采纳”后，显式 PUT 保存候选字段（provenance=code-ai + confidence）
#      目标当前是 manual（r5），先不带 force 会 409 provenance_protected
$adopt = @{
  display_name = '左轮实际速度'; unit = 'm/s'; range = @{ min = -5; max = 5 }; tags = @('speed')
  provenance = 'code-ai'; confidence = 0.75; expected_revision = 5
}
$r = Invoke-AnnotationApi -Method PUT -Path "/annotations/$Build/$Key" -Body $adopt
$r.Status                              # 409
$r.Json.code                           # provenance_protected

# 10c) 用户确认覆盖后带 force:true 重发 → 保存为 code-ai（r6）
$adopt.force = $true
$r = Invoke-AnnotationApi -Method PUT -Path "/annotations/$Build/$Key" -Body $adopt
$r.Status                              # 200
$r.Json.revision; $r.Json.provenance; $r.Json.confidence; $r.Json.author  # 6 code-ai 0.75 local
```

- 请求 body 仅允许 `var` 与 `source_text`（`source_text` ≤500,000 字符，> 上限 422；请求体 >8 MiB → 413）；`var` 只回显白名单字段并用于候选生成，不查索引、不要求变量存在。
- 目标当前是 `manual`/`imported` 时，不带 `force` 的 code-ai 写入被拒（409 `provenance_protected`）；禁止自动 force。若目标尚未标注，`expected_revision:0` 可直接保存为 `code-ai`。
- 执行了 §10 后主示例记录变为 `code-ai` r6；可再用 `manual` 的 PUT 人工覆盖回来（人工覆盖不需要 force），或 `DELETE` 清理。

## 11. 错误与限制速查

| 状态 | 典型场景 / 响应 |
| --- | --- |
| 200 | 读写成功；DELETE 幂等 `deleted:false`；restore 成功；suggest 成功 |
| 401 / 403 | 现有 `require_edit` 拒绝：未配对/跨源/错误 Origin 等 → `{"detail":"..."}`（由现有鉴权给出） |
| 404 | `GET` 当前无标注 `{"detail":"标注不存在"}`；restore 目标不存在 `{"detail":"找不到修订版本：N"}` |
| 409 | 顶层 `detail` + `code` + `existing`：`revision_mismatch`（乐观锁，含新建的 0）或 `provenance_protected`（来源覆盖保护） |
| 413 | 请求体超限：upsert/DELETE/restore 默认 **1 MiB**；suggest 默认 **8 MiB** → `{"detail":"上传超出限制"}` |
| 422 | 字段/参数/body 校验失败（业务 `AnnotationValidationError` → `{"detail":"中文说明"}`；FastAPI 查询/路径类型错误 → `{"detail":[...]}` 数组）：未知字段、空 patch、内容全空、非法 key/limit/offset、`force` 非布尔、`expected_revision` 非法、`source_text` 超 500k 等 |
| 500 | 未预期内部错误（`{"detail":"标注服务未初始化"}`、`{"detail":"授权依赖未返回有效主体"}` 或纯文本 `Internal Server Error`；不回显内部异常文本） |
| 503 | SQLite 锁/忙 → `{"detail":"标注库繁忙，请稍后重试","code":"busy"}`，稍后重试 |

- 路径 key：`build_id ≤128`、`var_key ≤256`（去首尾空白后非空；无内部空白/控制字符）。
- 标注是**查询时的当前态**，不是录制快照，也不是 MCU LOG：不下发设备、不改变采样/订阅/录制/参数写入；当前历史/LOG 也不会自动附加标注。
- 无独立只读 token/角色、无 force 令牌、无独立写入开关、无限流配额/独立审计；单一权威 SQLite（每个网关自己的 `data_dir/gateway.sqlite3`，Host 与 Edge 不互相同步/代理标注）。

## 12. 可选：MCP 只读工具（开发者通道，普通用户不需要）

若你使用 MCP stdio 客户端，`python -m smartcar_debug.mcp_server` 额外注册了 3 个**只读/不落库**标注工具（旧 16 + 3 = 19 个）：`smartcar_search_annotations`、`smartcar_get_annotation`、`smartcar_suggest_annotation`；写工具 `smartcar_annotate_variable` **不注册**。它们直接读网关的本地数据目录，启动时必须指定与网关相同的 `--data-dir`（或环境变量 `SMARTCAR_MCP_DATA_DIR`；默认 `~/.smartcar-debug/host`）：

```powershell
$env:PYTHONPATH = "$PWD\gateway"
python -m smartcar_debug.mcp_server --data-dir $tmp --base-url 'http://127.0.0.1:18965'
```

然后向该进程 stdin 逐行发送 JSON-RPC 2.0（每行一条），例如：

```json
{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2024-11-05","clientInfo":{"name":"demo","version":"1"}}}
{"jsonrpc":"2.0","id":2,"method":"tools/list","params":{}}
{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"smartcar_search_annotations","arguments":{"query":"速度","limit":10}}}
{"jsonrpc":"2.0","id":4,"method":"tools/call","params":{"name":"smartcar_get_annotation","arguments":{"build_id":"97dcbfe10e3ad7ac477f8b2d02616b39","var_key":"fd589be1a31876ba71c30a891aa3ef77"}}}
```

- 工具返回 `isError:false` + `content[0].text`（JSON 字符串）/ `structuredContent`；每个响应带 `annotation_semantics`，明确“当前态、不是录制快照、不是 MCU LOG”。
- 写标注请走人工前端或上面的 HTTP PUT；MCP 没有写标注能力，也不会有 `force`/自动保存。
- 细节、参数表与错误码见 [变量标注 MCP 接入](../../docs/变量标注MCP接入.md)。

## 13. 本文件示例的验证方式（如实说明）

- 2026-12-16，在仓库外临时目录 + 临时回环端口（`--mode host --demo --no-browser --port 18965 --data-dir <temp>`）启动当前工作树的真实网关；**从本文件抽取全部 PowerShell 代码块（跳过两段长期运行的启动命令）按顺序执行**，在 **Windows PowerShell 5.1 + `curl.exe`** 下跑通 §0.1–§11；上面的状态码、字段、`detail` 文案、revision 序列均来自该次实测（时间为当时值，`created_at/updated_at/instance_id` 每次运行不同）。
- 同时以 TestClient 方式运行的集成测试 `tests/test_annotation_integration.py`（`app-wiring` 维护）在 14:46 复跑 **25 tests, OK**；路由层测试 `tests.test_annotation_routes`（80 项）、数据层 `tests.test_annotations`（57 项）、MCP 相关测试（`test_annotation_mcp_wiring` 18 项等）的实测数字见对应文档；本文作者未重跑全量测试。
- 未验证：真实 Edge/HTTPS 配对下的本文件示例（权限/actor 由集成测试与 HTTP 文档覆盖）、真实浏览器、真实模型/Codex 集成（AI 延期）、真机（标注不触设备）。
- 相关文档：[变量标注 HTTP 接入](../../docs/变量标注HTTP接入.md)（完整契约与错误表）· [变量标注 MCP 接入](../../docs/变量标注MCP接入.md) · [变量标注前端接入](../../docs/变量标注前端接入.md) · [变量标注与标签设计](../../docs/变量标注与标签设计.md) · [Codex 后端接入清单](../../docs/Codex-后端接入清单.md) · [文档地图](../../docs/README.md)
