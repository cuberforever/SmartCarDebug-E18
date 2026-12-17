# 变量标注 Excel 导入导出（PC 侧工具原型）

> 状态：**PC 侧工具原型**（`gateway/smartcar_debug/annotation_io.py` + `tests/test_annotation_io.py`）。
> 当前**未接入**网关 app / HTTP 路由 / Web 工作台 / VS Code 扩展 / MCP，也没有新的按钮或端点；
> **不新增任何依赖**（运行时只用 Python 标准库 `zipfile` + `xml.etree.ElementTree`），不改 `pyproject.toml`、
> 不重建 Edge 包。v1.0 发布说明中“导入导出/Excel 延后”的口径仍然成立：本模块是仓库中的可选原型，
> 需要时应由 lead 决定是否纳入后续版本或 PC 工具链，不能当作 v1.0 已上线功能验收。

## 1. 范围与边界

- 只做本地 SQLite 数据目录中的标注与变量元数据导出/可选安全导入；**不连接真实板子、串口、Edge、网络或外部模型**，
  不读取 secret/凭据，不做 AI 推断，不调用 `/suggestions` 或任何模型 API。
- 不直接执行 SQLite SQL：导出和导入都通过 `VariableAnnotations` 的公开 API（`list/get/upsert`）访问标注，
  变量元数据只读 `Store.list_indexes()` / `Store.index()`；不修改 `idx` / `state` 等其他表，不改删除语义。
- 导出为可读 `.xlsx`，兼容 Excel/openpyxl 打开、中文、空表（三张表都有表头）。
- 导入是**可选**能力，默认 **dry-run** 只返回预览/冲突；只有显式 `apply=True` 才逐项调用
  `VariableAnnotations.upsert(..., expected_revision=..., force=...)`。**不会自动 force 覆盖 manual**。
- Excel 公式、外部链接、宏、加密包、XML `DOCTYPE/ENTITY` 均不执行；`Annotations` 表中的公式单元格，以及
  含宏、外部链接关系/部件或 XML `DOCTYPE/ENTITY` 的工作簿会被拒绝（其他工作表不解析、不执行）。
- 与 session manager 的关系：`Annotations` 工作表是一个独立、可复用的交换表结构（见 §4），
  session manager 工作簿内若带同名列的 `Annotations` 表，可直接被本模块读取；本模块导出的 `Annotations` 表
  也可作为其数据来源。当前仓库**没有** session manager 代码，因此这是格式契约，不是已完成的外部工具联调。
- 与 v1.0 发布包的关系：本模块是后续新增的 PC 侧原型，未改发布产物、未重建 Edge 包、未修改现有
  `gateway/smartcar_debug/annotations.py`/HTTP/前端/E18 或 `gateway/smartcar_debug/app.py`；打包时是否包含本模块由后续发布流程决定。

相关文件：

| 文件 | 作用 |
| --- | --- |
| [`gateway/smartcar_debug/annotation_io.py`](../gateway/smartcar_debug/annotation_io.py) | `export_xlsx` / `import_xlsx`、xlsx 读写（纯标准库）、CLI（`python -m smartcar_debug.annotation_io`） |
| [`tests/test_annotation_io.py`](../tests/test_annotation_io.py) | 临时 `Store` + `VariableAnnotations` 的导出/导入/冲突/校验/损坏文件/CLI 测试（19 项；openpyxl 仅测试可选依赖） |
| `docs/变量标注Excel导入导出.md` | 本文档 |

## 2. CLI 用法

`python` 为占位符；仓库开发环境需让 `gateway/` 在 `PYTHONPATH` 中（或安装网关包）。示例为 PowerShell：

```powershell
$env:PYTHONPATH = "gateway"
$DataDir = "C:\path\to\gateway-data"   # 含 gateway.sqlite3，须与网关 --data-dir/data_dir 一致
python -m smartcar_debug.annotation_io export --data-dir $DataDir --output annotations.xlsx

# 按 build / flags / 标签 / provenance 过滤
python -m smartcar_debug.annotation_io export --data-dir $DataDir --output annotations-a.xlsx `
  --build-id <32位build_id> --flags annotated,writable --tag 速度 --provenance manual

# 默认 dry-run：校验 + 返回预览/冲突 JSON，不写标注
python -m smartcar_debug.annotation_io import --data-dir $DataDir --input annotations.xlsx

# 显式应用非冲突行（冲突跳过并报告，不会自动 force）
python -m smartcar_debug.annotation_io import --data-dir $DataDir --input annotations.xlsx --apply

# 用户已明确确认覆盖：才加 --force（可跳过文件 revision 差异并允许覆盖 manual/imported 保护）
python -m smartcar_debug.annotation_io import --data-dir $DataDir --input annotations.xlsx --apply --force
```

- `--data-dir` 默认 `~/.smartcar-debug/host`（与 MCP 的默认数据目录一致），必须已存在且包含 `gateway.sqlite3`；
  不会为不存在的路径自动建空库。CLI 只操作该本地目录，不连远程 Host/Edge。
- 导出结果和导入 dry-run/apply 结果都以 UTF-8 JSON 打到 stdout；错误信息打到 stderr。
- 退出码：成功完成导出或导入命令（含 dry-run、apply 中报告冲突）为 `0`；文件/校验/数据目录等错误为 `1`；
  argparse 参数错误由标准库返回 `2`。冲突是否发生看 JSON 的 `summary`/`conflicts`，不要只看退出码。
- `--flags` 可重复传，也可在一个值中逗号分隔；`--provenance` 只接受 `manual` / `code-ai` / `imported`。

## 3. 库用法

```python
from pathlib import Path

from smartcar_debug.annotation_io import export_xlsx, import_xlsx
from smartcar_debug.annotations import VariableAnnotations
from smartcar_debug.store import Store

data_dir = Path(r"C:\path\to\gateway-data")
store = Store(data_dir)
annotations = VariableAnnotations(store)
try:
    # 导出：返回 JSON 友好的摘要；store 省略时使用 annotations.store
    summary = export_xlsx(
        annotations,
        r"C:\path\to\annotations.xlsx",
        store=store,
        build_id=None,                 # 或指定 build_id
        flags=["annotated"],           # 可选；见 §4.3
        tag=None,                      # 精确标签过滤（大小写不敏感）
        provenance=None,               # manual / code-ai / imported
    )

    # 默认 dry-run：验证整本工作簿，逐项检查 create/update/unchanged/conflict，不写库
    preview = import_xlsx(r"C:\path\to\annotations.xlsx", annotations)
    print(preview["summary"], preview["conflicts"])

    # 用户确认后应用非冲突行；默认 force=False，不能自动覆盖 manual
    applied = import_xlsx(r"C:\path\to\annotations.xlsx", annotations, apply=True)

    # 只有用户明确确认覆盖时才显式 force=True
    forced = import_xlsx(
        r"C:\path\to\annotations.xlsx", annotations, apply=True, force=True
    )
finally:
    annotations.close()       # 只关闭当前线程 companion connection
    store.db.close()
```

- `annotations` 可以是 `VariableAnnotations` 实例，也可以是 `Store`（内部构造 `VariableAnnotations` 包装，通过其 API 操作）。
- `export_xlsx(annotations, output_path, *, store=None, build_id=None, flags=None, tag=None, provenance=None, exported_at=None)`
  返回 `output / format_version / exported_at / sheets / filters / annotation_count / variable_row_count /
  unannotated_variable_count / warnings`。
- `import_xlsx(source, annotations, *, apply=False, force=False)`：`source` 可为路径、`bytes` 或二进制流；
  返回结果结构见 §5.1。`apply`/`force` 必须是布尔值。
- 异常：`AnnotationIOError` 为基类；文件损坏/路径/压缩包/公式/外部链接/宏等抛出 `AnnotationFileError`；
  表头或行校验失败抛出 `AnnotationImportError`（继承 `AnnotationIOError`/`ValueError`，`.errors` 为
  `[{"row", "column", "message"}, ...]` 列表，整份文件拒绝、不会部分写入）。

## 4. Excel 工作簿与列定义

工作簿固定包含三张表：`Annotations`、`Variables`、`Meta`（`FORMAT_VERSION = 1`）。导出即使没有任何数据也会写出
三张表的表头。导入**只读取 `Annotations` 工作表**（按表名查找）；`Variables`/`Meta` 在导入时忽略，
因此 session manager 等工作簿只要保留同名的 `Annotations` 表及精确列集合即可直接导入。

### 4.1 `Annotations` 工作表（导入读取的唯一表）

列集合必须与下表完全一致（列顺序不限；未知列、缺列、重复表头、空表头都会拒绝）：

| 列 | 导出/单元格格式 | 导入校验与用途 |
| --- | --- | --- |
| `build_id` | 字符串 | 必填；非空、无空白/控制字符、≤128 字符；与 `var_key` 组成主键 `(build_id, var_key)` |
| `var_key` | 字符串 | 必填；非空、无空白/控制字符、≤256 字符；同一 `(build_id, var_key)` 出现两行直接拒绝 |
| `name` | 字符串或空 | 变量元数据（来自索引），仅供参考；非空须为字符串且不超过 1024 字符，不参与 upsert |
| `file` | 字符串或空 | 同上，源码相对路径元数据 |
| `type` | 字符串或空 | 同上，变量类型名元数据（索引 `type_name`） |
| `size` | 正整数或空 | 变量大小元数据；非空须为 ≥1 的整数 |
| `display_name` | 字符串或空 | 中文名；空=清除/null；沿用数据层长度/控制字符校验（≤256） |
| `description` | 多行字符串或空 | 说明；空=清除/null；允许换行/制表符，不允许其他控制字符（≤4000） |
| `unit` | 字符串或空 | 单位；空=清除/null；≤64 |
| `range` | `min..max`、`min..` 或 `..max`；空=无 | 仅显示/期望范围，不是写入安全范围；有限数字，`min <= max`；至少一个边界；空=null |
| `enum_labels` | `0=IDLE; 1=RUN`；空=`{}` | 原始值→标签；`;` 分隔项，首个未转义 `=` 分隔键/标签；`\` 转义 `\;`、`\=`、`\\`；空键/空标签/重复键拒绝；≤256 项 |
| `tags` | `速度, 左轮`；空=`[]` | 逗号分隔；`\` 转义 `\,`、`\\`；空项拒绝；沿用数据层去重/长度限制（≤32 个、每个 ≤64 字符） |
| `provenance` | `manual` / `code-ai` / `imported` | **必填**；只接受这三个值；空白/其他值拒绝 |
| `confidence` | 0–1 数字或空（允许数值文本） | 有限数字 0–1 或空；`provenance=code-ai` 时**必须非空** |
| `author` | 字符串或空 | 空=清除/null；≤128 |
| `updated_at` | ISO-8601 UTC，如 `2026-12-16T10:00:00.000Z` | 信息列；导入校验格式（空或 `YYYY-MM-DDTHH:MM:SS[.sss]Z`），但不覆盖服务器时间戳 |
| `revision` | 非负整数或空 | 乐观锁参考；空/0 视为“期望新建”；正数用于比较目标已有标注的当前修订（见 §5.2） |

- 导入采用**整行替换语义**：上述 9 个标注字段（`display_name/description/unit/range/enum_labels/tags/provenance/
  confidence/author`）全部显式传给 `upsert`；空单元格表示清除 `null`/`{}`/`[]`，不是“保留旧值”。若 9 个字段全部为空，
  整行校验失败（导入不删除标注，删除仍需通过现有 API/UI）。
- 导出序列化说明：
  - `range` 按整数/浮点最短可读形式输出，如 `-5..5`、`0..`、`..10.5`；导入时 `1...5`、`1~5`、`nan..1` 等非法格式拒绝。
  - `enum_labels` 按数值键优先、再字符串键稳定排序；标签中的 `;`、`=`、`\` 用反斜杠转义，例如 `0=空闲\;待机`。
  - `tags` 用 `, ` 连接；标签中的 `,`、`\` 用反斜杠转义。
  - `updated_at` 从记录时间戳（epoch 毫秒）转为 UTC ISO 字符串；`revision` 为当前记录修订号。
  - 单元格文本遵循 Excel 32767 字符上限；导出时单个序列化单元格超限会报错而不是截断。
- 导入只接受字符串/数字/内联字符串/共享字符串单元格；布尔、错误值、日期类型单元格拒绝。
  公式单元格（`<f>`）在读取阶段直接拒绝，不评估公式也不读取缓存结果；数据行中出现表头外列也拒绝。

### 4.2 `Variables` 工作表（变量目录参考，导入不读取）

列顺序：`build_id, var_key, name, file, type, size, scope, line, address, encoding, section, writable, readable,
annotated, display_name, description, unit, range, enum_labels, tags, provenance, confidence, author, updated_at, revision`。

- 列出所选 build（及通过 flags 过滤的行）的全部索引变量：**未标注变量也列出**，其 14 个 annotation 字段
  （`display_name` 到 `revision`）留空，`annotated=false`。
- 已标注变量填写 annotation 列（序列化规则同 `Annotations`），`annotated=true`。
- 孤儿标注（`Annotations` 中存在但索引中没有对应变量的 `(build_id, var_key)`）也会列出：变量元数据列留空，
  annotation 列有值，`annotated=true`。索引若没有 `build_id`，在未指定 `--build-id` 时该索引变量行的
  `build_id` 留空并在 Meta/警告中提示。
- `address` 导出为十六进制字符串（如 `0x20000000`）；`writable`/`readable` 为 `"true"`/`"false"`；
  `scope/line/encoding/section` 来自只读索引。导入**不使用**此表，因此手工修改此表不会落库；
  如需新增/修改标注，请以 `Annotations` 表为准（从未标注变量复制 `build_id/var_key` 到 `Annotations` 再填写）。

### 4.3 `Meta` 工作表（信息表，导入不读取）

两列：`key`、`value`。导出包含：

`format_version`、`generator`、`exported_at`、`build_id_filter`、`flags_filter`、`tag_filter`、`provenance_filter`、
`build_ids`（逗号分隔）、`annotations_sheet`、`annotation_count`、`variable_count`、
`unannotated_variable_count`、`row_count`；存在警告时追加 `warnings`。空过滤条件/空值为空单元格。
Meta 仅供人看或外部工具参考，导入不依赖它（因此 session manager 用自己的 Meta 或用本模块导出的
`Annotations` 表均可）。

### 4.4 过滤语义

导出支持：

- `build_id`：只选该 build 的索引变量和标注（`VariableAnnotations.list(build_id=...)`）。
- `flags`：接受逗号/空白分隔字符串、字符串数组或 `{flag: bool}` 映射；多个条件为 AND。
  可用 token：`annotated`、`unannotated`、`orphan`、`writable`、`readable`，以及 provenance 名
  `manual` / `code-ai` / `imported`。`annotated` 与 `unannotated` 不能同时给出；未知 token 报错。
- `tag`：精确标签过滤（不区分大小写，沿用数据层规则）。
- `provenance`：按 provenance 过滤标注。

`build_id`/`flags` 同时作用于 `Annotations` 行集合和 `Variables` 行集合；`tag`/`provenance` 先过滤标注集合，
`Variables` 中未通过标注过滤的变量会以“未标注”形态出现（annotation 列为空、`annotated=false`）。
过滤条件会写入 Meta；`Annotations` 中不包含未标注行。

## 5. 导入校验、预览与保护规则

### 5.1 流程与结果结构

1. **文件安全读取**：本地路径/字节/流，限制大小（xlsx ≤32 MiB、zip 条目 ≤512、解压总量 ≤64 MiB、
   Annotations 表 ≤32 MiB、≤50000 非空行、≤2000000 单元格）；拒绝损坏 zip、加密条目、重复条目、非法路径、
   宏（`vbaProject`/`macroEnabled`）、外部链接（`externalLinks` 部件或任意 `.rels` 中的 `TargetMode="External"`/
   带协议的 Target）、缺少必需部件、XML `DOCTYPE`/`ENTITY`/损坏、`Annotations` 公式单元格。
   只解析 `Annotations` 表，其他工作表/公式/外部链接不执行。
2. **整份校验（全量失败即拒绝）**：表头、字段类型/长度/范围、枚举/标签转义、provenance/confidence、
   `(build_id, var_key)` 重复、空内容等有任何错误就抛 `AnnotationImportError`，**不产生任何写入**；
   `errors` 给出最多 500 条 `row/column/message`。
3. **逐行预览/应用**：对每条合法行调用 `annotations.get(build_id, var_key)` 计算
   `create` / `update` / `unchanged` / `conflict` 与 `changes`。
4. **仅 `apply=True` 时写库**：非冲突且有变化的 `create`/`update` 行逐项调用
   `annotations.upsert(record, expected_revision=..., force=force)`；每个 upsert 独立事务（不是跨行全局事务）。
   冲突或在 upsert 时发生并发 `AnnotationConflict` 的行被跳过并在报告中列出，**不写库**。
   冲突报告只存在于返回的 JSON/内存中，不落任何数据库表或文件。

返回结果（JSON 友好字典）：

```text
{
  "dry_run": true|false,
  "apply": true|false,
  "force": true|false,
  "format_version": 1,
  "source": "<path|bytes|stream>",
  "items": [
    {
      "row": <Excel 1-based 行号>,
      "build_id": "...", "var_key": "...",
      "source_revision": <文件 revision，空/0 为 0>,
      "action": "create"|"update"|"unchanged"|"conflict",
      "applied": false|true,
      "record": {build_id, var_key, ...9 个标注字段},
      "existing": <导入前当前记录快照或 null>,
      "changes": {字段: {"old": ..., "new": ...}},
      "conflict": null | {"code": ..., "message": ..., "existing": ...},
      "stored": <apply 成功后的持久记录或 null>
    }
  ],
  "conflicts": [
    {"row": ..., "build_id": "...", "var_key": "...",
     "code": "revision_mismatch"|"provenance_protected", "message": "...", "existing": ...}
  ],
  "summary": {
    "total": ..., "create": ..., "update": ..., "unchanged": ...,
    "conflict": ..., "applied": ..., "skipped": ...
  },
  "warnings": ["..."]
}
```

- dry-run 时所有 `applied=false`、`stored=null`，`summary.applied=0`，`summary.skipped=total`；
  `conflicts` 仍列出会阻止写入的冲突（`conflict` 计数包含在 `skipped` 中）。
- `summary.create/update/unchanged/conflict` 按每项最终 `action` 统计；若 apply 时并发冲突把某项改为
  `conflict`，统计随之更新。

### 5.2 冲突与 force 语义

| 场景 | 默认（`force=False`） | 显式 `force=True` |
| --- | --- | --- |
| 目标不存在该 `(build_id, var_key)` | `create`，`expected_revision=0`；文件 `revision` 是正数也允许（跨数据库/团队导入新建） | 同左 |
| 目标已存在，内容与文件完全一致（9 个标注字段相等） | `unchanged`，跳过不 upsert，不产生新修订；即使文件 revision 不同也按无变化跳过 | 同左 |
| 目标已存在，内容有变化；文件 `revision`（空/0 视作 0）等于当前 `revision` | `update`，`expected_revision=当前 revision` | `update`，`expected_revision=当前 revision`，`force=True` 传给 upsert |
| 目标已存在，内容有变化；文件 `revision` 与当前不同（或文件为空/0 而目标是已有记录） | 冲突 `revision_mismatch`，不写库 | `update`：不再比较文件 revision，但 `expected_revision` 锚定到本次观察到的当前 revision，并发修改仍会触发 `revision_mismatch`；`force=True` 传给 upsert |
| 目标已有 `manual`，导入内容 `provenance` 为 `imported` 或 `code-ai` | 冲突 `provenance_protected`，不写库 | 允许覆盖（用户明确确认），写入新修订，provenance 变为导入值 |
| 目标已有 `imported`，导入内容 `provenance` 为 `code-ai` | 冲突 `provenance_protected`，不写库 | 允许覆盖（用户明确确认），`code-ai` 必须带 confidence |
| 目标已有任意来源，导入内容为 `manual` | 允许（数据层“人工优先”规则），但仍受 revision 乐观锁约束 | 同左（force 跳过文件 revision 差异） |

- **不会自动 force**：默认 `force=False`；只有调用方/CLI 显式传 `force=True`（对应 `--force`）才会把 `force` 传给
  `upsert`。`provenance_protected` 冲突不会触发任何自动重试或覆盖。
- `force=True` 的语义仅用于用户已确认“采用导入版本覆盖本地”的场景；它不会关闭 SQLite 事务/乐观锁保护，
  也不代表导入内容本身可信。
- `unchanged` 判断基于 9 个标注字段的规范化值（range 映射、enum 映射、tags 列表等），不比较 `author`/时间戳之外的元数据列
  （`name/file/type/size/updated_at` 不参与记录内容相等性；`author/provenance/confidence` 属于 9 字段会参与）。
- 目标已有记录时 `expected_revision` 始终取当前观察到的修订号；预览与 apply 分两步时若数据库被其他写入改动，
  apply 的逐项 upsert 仍会因修订号变化抛出 `AnnotationConflict`，该项按冲突跳过，不会静默覆盖。

### 5.3 不落库/不删除/非原子边界

- dry-run、校验失败、冲突行均不写入任何标注或修订；冲突报告不落库。
- 导入只按表中行执行 `upsert`，**不删除**工作表中缺席的标注；如需删除请用现有 API/HTTP/UI。
- apply 逐项独立提交：若文件中既有可应用行又有冲突行，可应用行会写入、冲突行跳过；不是整份文件的原子事务。
  建议先 dry-run 检查 `conflicts`，再决定是否 `--apply`（需要覆盖本地冲突时由用户明确决定是否 `--force`）。
- 不修改 `idx`/`state`/录制/历史/方案/Flash 等任何其他数据；不发起设备命令、网络请求或模型调用。

## 6. 与 session manager 的 `Annotations` 工作表复用关系

- `Annotations` 表头是稳定的 18 列契约（`ANNOTATION_COLUMNS`，`FORMAT_VERSION = 1`），序列化格式见 §4.1。
  `import_xlsx` 只按工作表名 `Annotations` 查找并校验精确列集合，**不要求**同工作簿包含本模块的
  `Variables`/`Meta` 表，也不会读取或改写它们。因此：
  - session manager 生成的工作簿只要带一个名为 `Annotations`、列名完全一致（顺序可不同）的工作表，
    即可直接交给 `import_xlsx`（默认 dry-run 预览/冲突）；
  - 本模块导出的 `Annotations` 工作表可被 session manager 复用作标注 sheet（或从导出的工作簿中复用其布局）；
  - 若其他工具在 `Annotations` 表中增加额外列，本模块会按“未知列”拒绝，需要保持这 18 列或使用独立工作表；
    `Meta` 表中的版本/过滤信息仅供各自工具参考，本模块导入不依赖 `Meta`。
- 当前仓库未包含 session manager 实现，本关系是格式契约与兼容性设计，未经外部 session manager 真机/端到端联调验证。
- `Variables` 表包含巡检/批量使用的中文/标签/枚举等可读序列化列，适合作为变量目录模板；导入逻辑只作用于
  `Annotations`，若后续需要直接导入 `Variables` 表或将 session manager 的筛选/分组列纳入，应另行设计契约。

## 7. 测试与覆盖

- 测试文件：`tests/test_annotation_io.py`，运行（从仓库根目录）：

  ```powershell
  $env:PYTHONPATH = "gateway"
  python -m unittest tests.test_annotation_io -v
  ```

  本机（Python 3.14.2，openpyxl 3.1.5）结果：`Ran 19 tests` / `OK`。若环境没有 openpyxl，
  两个 openpyxl 互操作测试会跳过，其余测试仍使用标准库完成。
- 覆盖要点：
  - 导出：xlsx 结构与标准库 zipfile/XML 读回、中文/多行说明/枚举/标签/范围、未标注变量空白 annotation 列、
    孤儿标注、空库与空标注表、meta 版本/导出时间/build/过滤条件、build/flags（含映射）/tag/provenance 过滤、
    特殊字符转义与导入新库的完整往返；
  - 导入预览/应用：默认 dry-run 不写库、create/update/unchanged 与修订日志、revision_mismatch 报告与跳过、
    manual 保护与显式 force、imported→code-ai 保护、跨库新建与空/0 revision、force 锚定观察修订、
    通过假 `VariableAnnotations` 包装验证 upsert 参数与冲突不调用 upsert、openpyxl 修改导出文件后再导入；
  - 严格校验/安全：缺表/缺列/未知列/重复表头/数字表头/表头外数据列、重复 `(build_id,var_key)`、
    40+ 非法字段值（类型/长度/控制字符/range/enum/tags/provenance/confidence/code-ai/空内容/updated_at/revision/size）、
    非法转义、布尔单元格、头表空表 no-op；
  - 损坏/不安全文件：非 zip、截断 zip、缺失文件、流垃圾、公式单元格、外部链接部件/关系、宏部件/类型、
    关系路径穿越、缺 `[Content_Types].xml`、损坏 XML、XML DOCTYPE/ENTITY；
  - CLI：`export --flags`、`import` dry-run、`import --apply`、错误数据目录退出码；所有测试只用临时目录/临时 Store，
    不触真实板子、串口、网络或模型。

## 8. 未覆盖与不声称事项

- **未接入**：网关 app 路由、HTTP API、Web 工作台按钮、VS Code 命令/按钮、MCP 工具、session manager 外部实现；
  当前没有 `--web`/HTTP 导入导出发射入口，也没有 `pyproject.toml` console-script 入口（仅 `python -m smartcar_debug.annotation_io`）。
- **未改发布产物**：未新增依赖、未改 Edge 包/wheel/VSIX/前端/固件/`gateway/smartcar_debug/annotations.py`；本模块未包含在现有
  `dist/release-v1.0.0/` 或 hotfix Edge 包中，不能按 v1.0 已交付功能验收。
- **未做**：跨固件继承、数组/结构体批量、标签管理增强、Host↔Edge 标注同步、CSV/ODS/旧 `.xls`、加密工作簿、
  宏工作簿、公式计算/外部链接解析、按行级 force 交互、导入删除或清空语义、跨行全局原子事务/回滚、
  冲突解决 UI、Excel 样式/批注/合并单元格/隐藏表保留、导入 `Variables`/`Meta` 修改、超大工作簿流式处理。
- **验证边界**：本机通过 openpyxl 3.1.5 与标准库 zip/XML 读取验证；未在 Microsoft Excel GUI 中人工逐项打开验收，
  未在真实 OrangePi/Edge/板子上运行（本工具本来就只面向 PC 侧本地数据目录）。
- 设计上不读取 secret/凭据、不调用外部模型或网络；导入工作簿视为不可信输入，严格限制/拒绝公式、外部链接、宏和
  XML 外部实体；但导入内容本身仍来自用户文件，落库前建议先 dry-run 检查 `items`/`conflicts`。
