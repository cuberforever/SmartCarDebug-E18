# History 查询隔离原型

> 对应第三轮审计高优先级：**History 大查询在 async 路由里同步解析 MCAP，可能阻塞 Edge 事件循环/耗尽内存**。
> 状态：**独立原型，尚未接入**。本子任务只新增 3 个文件；`gateway/smartcar_debug/app.py`、`history.py`、其他源码、现有测试、前端、E18 均未修改；未 Git commit。
>
> 编写时间：2026-12-16（Asia/Shanghai）。建议 diff 的基线是当时的 `gateway/smartcar_debug/app.py`：921 行、44,368 B、SHA-256 `26a882aa3a95d6b2a71ae627bbc5f591f006f0990e0644d4232f7896c36c28d2`、mtime 2026-12-16 03:59:40。其他任务若继续改 `app.py`，请按上下文重新对齐（该 diff 在编写时已用 `git apply --check` 验证可应用，并在临时副本上 `py_compile` 通过；**没有真正应用**）。
>
> 验证范围：纯标准库单测 **36 项通过**（Python 3.12.14 与 3.13.11）；**未**运行 FastAPI/HTTP、真实 History/MCAP、Host→Edge 代理、Edge/香橙派或板子；详见 §7。

## 1. 交付物与结论

| 文件 | 内容 |
| --- | --- |
| [gateway/smartcar_debug/history_query_runner.py](../gateway/smartcar_debug/history_query_runner.py) | `HistoryQueryRunner`、结构化异常、可选样本预算/预检、`estimate_history_samples()` |
| [tests/test_history_query_runner.py](../tests/test_history_query_runner.py) | 36 项纯 stdlib 测试；假查询函数/假 History；不触真实 MCAP、串口、板子、网络、FastAPI |
| [docs/History查询隔离.md](History查询隔离.md) | 本文：语义、边界、风险、建议接入 diff、验证证据 |

原型解决的问题：

1. 本地 `History.*` 查询不再在 async 路由里同步执行，而是投递到 **默认 2 个 daemon 工作线程**的固定线程池，调用方 `await runner.run(...)` 期间事件循环可继续处理 `/latest`、心跳、写入等请求（测试用阻塞 `threading.Event.wait` + asyncio ticker 验证）。
2. 线程数、队列长度都有硬上限：总在途上限 `max_workers + max_queue`；满时**立即**抛 `HistoryQueryQueueFull`，不会把任务继续堆进 `ThreadPoolExecutor` 的无界队列。
3. 支持每次查询的 `timeout`、`max_query_samples`；超时/超样本预算分别抛结构化的 `HistoryQueryTimeout` / `QueryBudgetExceeded`，不改变 History 返回结构、不静默截断。
4. 支持排队中取消/超时（根本不执行）、运行中取消/超时（结果丢弃）、关闭（拒绝新查询、排队任务 `HistoryQueryClosed`、运行中任务允许收尾）。
5. 查询函数自己抛出的任何异常（含 `HistoryNotFoundError`、`HistoryValidationError`、普通 `ValueError`、甚至查询自己抛出的 `TimeoutError`）**原样透传**，不包装、不误分类。
6. runner 不打开、不持有、不关闭任何 Store / History / SQLite 连接；单测用 `weakref` + 仍可用的 `sqlite3.Connection` 验证。

**必须同时阅读的限制（§3.4 / §6）**：Python 线程无法被抢占，`timeout` 只能让调用方停止等待，不能让已经进入 `History.query_samples()` 的线程停下；`max_query_samples` 是样本计数 / 结果预算，不是峰值内存硬上限；`history.read_mcap(..., keep_samples=True)` 仍会整段加载一个 MCAP 分段。真正的"解析中途停止/硬内存上限"需要后续改 `history.py`（加协作预算检查点或流式读取），不在本原型范围。

## 2. API 速查

### 2.1 构造与默认值

```python
from smartcar_debug.history_query_runner import HistoryQueryRunner

runner = HistoryQueryRunner(
    max_workers=2,                    # 默认 2（要求 1–2 worker；小 Edge 可设 1）
    max_queue=8,                      # 默认 8；总在途容量 = max_workers + max_queue = 10
    default_timeout=15.0,             # 默认 15 秒；None 关闭默认超时
    default_max_query_samples=None,   # 默认不启用样本预算（opt-in）；None 或正整数
    thread_name_prefix="history-query",
)
```

| 参数 | runner 默认 | 说明 |
| --- | --- | --- |
| `max_workers` | `2` | 工作线程数（daemon，名字 `history-query-1..N`）；必须是 `>=1` 的 int（拒绝 `bool`/float/str） |
| `max_queue` | `8` | 除运行中任务外最多再排队的数量；`0` 表示没有等待位；总在途 = `max_workers + max_queue` |
| `default_timeout` | `15.0` s | 每次查询默认 wall-clock 预算，**从提交时刻起算，含排队等待**；`None` 关闭默认值；非法值在入队前抛 `TypeError`/`ValueError` |
| `default_max_query_samples` | `None` | 默认样本预算；`None` = 仅当调用方显式传 `max_query_samples` 时才检查；`>=1` 的 int |
| `thread_name_prefix` | `"history-query"` | 非空字符串，仅用于日志/调试 |

构造失败（参数非法）发生在启动线程之前。runner 不接收 `store` / `history` 等对象，也没有 `close()` 转发给任何连接所有者。

### 2.2 `await runner.run(function, *args, timeout=..., max_query_samples=..., sample_probe=None, **params)`

- `function`：**同步**查询函数（`History.query_samples` / `stats` / `list_segments` / ... 或假函数）。若传入 `async def` / 协程函数会抛 `TypeError`（应在调用方直接 `await`，不要交给 worker）。
- `*args, **params`：原样传给 `function`；History 的参数名（`device_id`、`var_keys`、`from_ms`、`max_points`、`include_incomplete`、`page`、`order` ...）无需转换。runner 不解析、不改写、不补默认值。
- 保留关键字（不会传给 History）：`timeout`、`max_query_samples`、`sample_probe`。三者都不在现有 History 查询签名中。
- 省略 `timeout` / `max_query_samples` → 用 runner 默认值；显式传 `None` → 本次关闭该预算（覆盖 runner 默认）。
- 返回 `function` 的返回值本身（`is` 同一对象），不包装成 envelope、不增加字段、不修改 dict。
- 失败：`HistoryQueryQueueFull`（同步、入队前）、`HistoryQueryClosed`、`HistoryQueryTimeout`、`QueryBudgetExceeded`；`function` 自己的异常原样重抛；任务被 `task.cancel()` 时抛 `asyncio.CancelledError`。

```python
result = await runner.run(
    bench.history.query_samples,
    sample_probe=history_probe,       # 可选；仅本次
    session_id=sid, var_key="v1", max_points=500,
    # 以下两个是 runner 保留关键字，不是 History 参数：
    timeout=5.0, max_query_samples=200_000,
)
```

### 2.3 其它公开方法

| 成员 | 说明 |
| --- | --- |
| `await runner.aclose(wait=True, timeout=None) -> bool` | **推荐**的异步关闭：不阻塞事件循环；拒绝新查询、清空排队（等待方收到 `HistoryQueryClosed`）、等待运行中任务结束最多 `timeout` 秒。全部工作线程退出返回 `True`，grace 到期仍未退出返回 `False`（runner 已关闭，可稍后再次 `aclose` 等待）。幂等。 |
| `runner.close(wait=True, timeout=None) -> bool` | 同步关闭；`wait=True` 会阻塞当前线程（若在事件循环线程调用会阻塞循环，建议只在非 loop 线程或 `await runner.aclose()` 中使用）。语义同 `aclose`。 |
| `async with runner:` / `with runner:` | 退出时分别调用 `await aclose()` / `close()`。 |
| `runner.closed` | 只读 bool；关闭开始后为 `True`。 |
| `runner.capacity` | `max_workers + max_queue`。 |
| `runner.stats()` | 一致快照（见下）；用于观测/测试，不暴露 HTTP 路由。 |
| `estimate_history_samples(history, **query_params) -> int \| None` | 可选预检估计器，见 §3.3。 |

`stats()` 字段：

| 字段 | 含义 |
| --- | --- |
| `max_workers` / `max_queue` / `capacity` | 配置与总容量 |
| `active` / `queued` / `in_flight` | 正在运行数 / 排队数 / 两者之和（含已被放弃但线程仍在跑的任务，`active` 不会因超时而提前减） |
| `workers_alive` / `closed` | 存活工作线程数 / 是否已关闭 |
| `accepted` | 成功入队过的任务总数（含随后超时、取消、关闭清理的） |
| `succeeded` / `failed` | 工作线程实际执行完成的结果：正常返回 / 抛异常（含预检和结果预算异常）；**即使调用方已超时/取消，只要线程跑完仍计数** |
| `budget_exceeded` | `failed` 中 `QueryBudgetExceeded` 的数量（当前即样本预算预检/结果超限；超时不计入这里，见 `timed_out`） |
| `timed_out` / `cancelled` | 调用方侧超时次数 / `CancelledError` 次数 |
| `abandoned_running` | 调用方放弃等待时任务已经处于运行状态、线程仍在后台收尾的次数 |
| `rejected_queue_full` / `rejected_closed` | 因队列满 / 已关闭而拒绝提交的次数 |
| `closed_queued` | 关闭时从队列中清理、收到 `HistoryQueryClosed` 的排队任务数 |

### 2.4 结构化异常

所有 runner 级异常继承 `HistoryQueryError(RuntimeError)`，带 `.operation`（查询函数名，日志/定位用）和 `to_dict()`（HTTP/日志友好的 JSON 结构）。**查询函数自身异常不继承这些类且原样透传。**

| 异常 | `code` | 触发 | 关键字段 |
| --- | --- | --- | --- |
| `HistoryQueryQueueFull` | `history_query_queue_full` | 提交时 `active + queued >= max_workers + max_queue`；任务未入队、不会执行 | `max_workers`、`max_queue`、`in_flight` |
| `HistoryQueryClosed` | `history_query_closed` | runner 已关闭时提交；或关闭时仍在排队的任务被清理 | `operation` |
| `QueryBudgetExceeded` | `query_budget_exceeded` | `max_query_samples` 被预检估计或结果样本数超过 | `budget="max_query_samples"`、`limit`、`observed`、`phase="preflight"\|"result"`、`field` |
| `HistoryQueryTimeout` | 同 `QueryBudgetExceeded`（`budget="timeout"`） | 等待超过 `timeout`；**同时是 `QueryBudgetExceeded` 与内置 `TimeoutError` 的子类** | `budget="timeout"`、`limit=timeout`、`observed=elapsed`、`phase="wait"`、`timeout`、`elapsed` |

`to_dict()` 示例（实际为 Python dict）：

```json
{
  "code": "query_budget_exceeded",
  "message": "历史查询超出样本预算：raw_total=6000 > max_query_samples=1000",
  "operation": "History.query_samples",
  "budget": "max_query_samples",
  "limit": 1000,
  "observed": 6000,
  "phase": "result",
  "field": "raw_total"
}
```

```json
{
  "code": "query_budget_exceeded",
  "message": "历史查询超时：已等待 15.002s，超过预算 15.000s",
  "operation": "History.query_samples",
  "budget": "timeout",
  "limit": 15.0,
  "observed": 15.002,
  "phase": "wait",
  "timeout": 15.0,
  "elapsed": 15.002
}
```

判断建议：`except HistoryQueryTimeout` → 504；`except QueryBudgetExceeded` → 422；`except HistoryQueryQueueFull` → 429；`except HistoryQueryClosed` → 503。捕获顺序必须把 `HistoryQueryTimeout` 放在 `QueryBudgetExceeded` 前面。`TimeoutError` 单独捕获时请用 `isinstance(exc, HistoryQueryTimeout)` 区分"runner 超时"与"查询函数自己抛的 TimeoutError"。

## 3. 预算语义与边界

### 3.1 `timeout`

- 计时从 `run()` 提交（入队）开始，到 worker 交付结果为止，**包含排队等待**。高负载下排队久的请求可能还没开始执行就超时；这是有意的（对调用方的端到端等待上限）。
- 排队中到期：任务在锁内从队列移除，**不会执行**；容量立即释放；`timed_out += 1`，不会增加 `abandoned_running`。
- **运行中到期**：`run()` 立刻抛 `HistoryQueryTimeout`，waiter 被取消，任务标 `abandoned`；但 Python 线程继续把 `History.*` 跑完（结果丢弃、不触发结果预算检查、不递送）。worker 槽位与 `active` 计数保持占用直到函数返回；`abandoned_running += 1`；线程返回后 `succeeded`/`failed` 仍按实际执行计数。
- `timeout=None`（构造默认或单次显式）表示不设等待上限；仍然受线程数、队列容量和预算约束。
- 非法 timeout（`<=0`、NaN/Inf、bool、非数字）在入队前抛 `TypeError`/`ValueError`。
- 超时不会让 `History` 的连接失效，也不会自动 `close()` 任何东西；同一个 worker 线程返回后会继续复用（History 的线程伴随连接仍在，见 §4）。

### 3.2 `max_query_samples`（结果/样本计数预算）

- **不修改 History 参数、不裁剪/截断返回值**：超限时不返回部分数据，而是抛 `QueryBudgetExceeded`；未超限时原样返回。
- 结果样本数的提取顺序：
  1. `Mapping` 中 `raw_total` → 字段名 `"raw_total"`（`History.query_samples` 的匹配原始样本数，首选）；
  2. 否则 `Mapping["samples"]` 是 `Mapping` 时取 `samples["count"]` → `"samples.count"`（`History.stats` 的 `samples.count`）；
  3. 否则 `Mapping["samples"]` 是 list/tuple 时取 `len` → `"samples"`；
  4. 顶层 list/tuple 取 `len` → `"result"`（方便假函数/小结果）；
  5. 其它形状（events/params/sessions/segments envelope 等）没有样本计数 → `None`，**不施加**样本预算（仍受 `timeout` 约束）。
- 所以把默认样本预算挂在全部 7 条 History 路由上是安全的：只有 `samples` / `stats` 的返回会被计数；`events` / `params` / `sessions` / `segments` 不会因为样本预算被误拒。
- 结果检查发生在 `History.*` 返回之后。`raw_total` 是实际匹配并扫描/累积的样本数（即使 `max_points` 降采样后 `total` 很小）；`stats` 的 `samples.count` 同理。
- `max_query_samples` 超限抛 `QueryBudgetExceeded(phase="result", field=..., observed=..., limit=...)`。
- 仅当 `max_query_samples` 非 `None` 才检查；runner 构造默认是 `None`（**可选项，默认不改变现有查询行为**），建议的 app 接入显式设 `100_000`（见 §5/§6）。

### 3.3 可选预检 `sample_probe` 与 `estimate_history_samples`

为了在**解析前**就拒绝明显超预算的宽查询，`run(..., sample_probe=callable)` 允许传一个同步估计器：在 worker 里、真正调用查询函数之前运行 `probe(*args, **params)`。若返回的整数 `> max_query_samples`，直接抛 `QueryBudgetExceeded(phase="preflight", field="segments.samples", ...)`，查询函数**不会执行**。

模块提供的 `estimate_history_samples(history, **query_params)` 只使用现有 `History.list_segments(..., verify="off")`（不改 `history.py`、不解析 MCAP），按 500/页翻页累加各分段索引里的 `samples` 字段：

- 若存在**样本级过滤**：`var_key`、`var_keys`、`call_site`、`source`、`line`、`from_ms`、`to_ms`、`from_us`、`to_us` 任一非 `None` → 返回 `None`，跳过预检。原因：分段 `samples` 是所有变量的总数，无法按变量/时间/调用点精确折算；拿它去拒绝带过滤的查询会**高估误拒**（例如 10 个变量里只查 1 个）。
- `device_id` / `build_id` / `session_id` 是会话级过滤，仍可预检；`include_incomplete` / `include_corrupt` / `recordings_dir` 原样转发给 `list_segments`；`max_points` / `page` / `page_size` / `order` 不影响原始样本数，忽略。
- 预检值是**估计**：未登记/活跃/旧格式分段的 `samples` 可能为 0 或滞后（低估）；因此结果检查始终保留；预检只能提前拒绝**保守估计已超限**的宽查询，不能当作硬上界。
- `probe` 抛异常或返回非负整数以外的值：runner 记录 WARNING 并**回退**到正常执行查询 + 结果检查（不把 probe 故障变成查询失败）。`None` 返回值视为"跳过预检"，不告警。
- 一个 `sample_probe` 是每次调用显式传入的，runner 不保存它，也不在构造时持有 `History`。
- 仅 `samples` / `stats` 路由传 `history_probe`；其它路由不传，避免把分段样本总数错误用于 events/params 等。

### 3.4 "不要无限解析"到底保证了什么、没保证什么

| 场景 | 行为 |
| --- | --- |
| 无 var/time/site 过滤的宽查询，预检估计 > 预算 | **不进入 `read_mcap`**；preflight `QueryBudgetExceeded` |
| 有 var/time/site 过滤的查询 | `estimate_history_samples` 返回 `None` → 跳过预检；`History.*` 完整解析后按 `raw_total` / `samples.count` 判定，超限为 result-phase `QueryBudgetExceeded`（**解析已经发生**） |
| 排队中 timeout / 取消 | 立即移出队列，不执行；容量释放 |
| 运行中 timeout / 取消 | 调用方在 `timeout` 内拿回异常；线程继续跑完当前 `History.*`，结果丢弃；worker 槽位占用到函数返回 |
| 关闭 | 排队任务 `HistoryQueryClosed`；运行中允许完成（`aclose` 最多等 grace） |
| 硬性内存峰值上限 / 解析中途停止 | **不支持**。`history._scan` → `read_mcap(path, keep_samples=True)` 会把每个分段全部样本 dict 载入后再过滤；一个巨大分段即使 `max_query_samples` 很小也会先被完整解析；要真正按预算中断需要改 `history.py` 的 `_scan`/`read_mcap`（协作检查点、流式读取、按分块统计） |

因此本原型对"无限"的约束是：**调用方等待有硬超时；并发有硬上限（默认 2 个 worker）；等待队列有硬上限（默认 8）；样本结果有可选计数上限 + 宽查询预检**。它不能终止已经进入 C 层/纯 Python 解析循环的线程；最多保证这种失控线程的数量不超过 `max_workers`，且不会继续接收新的大查询（队列满即拒）。

### 3.5 超时 / 取消 / 关闭对照表

| 时机 | timeout | 调用方 `task.cancel()` | `close()` / `aclose()` |
| --- | --- | --- | --- |
| 仍在排队 | 从队列移除，不执行；`HistoryQueryTimeout`；`timed_out+1` | 从队列移除，不执行；`CancelledError`；`cancelled+1` | 清空队列；等待方 `HistoryQueryClosed`；`closed_queued+1` |
| 已在运行 | 调用方 `HistoryQueryTimeout`；线程继续、结果丢弃；`abandoned_running+1` | `CancelledError`；线程继续、结果丢弃；`abandoned_running+1` | 允许跑完，结果仍交付给等待方；`aclose` 等它（或返回 `False`） |
| 已结束 | 正常返回/抛查询自身异常 | 若已结束则不会取消（正常返回/抛异常） | 已结束不重复处理 |
| 之后的新 `run()` | 正常受理（若未满/未关闭） | 正常受理 | `HistoryQueryClosed`，`rejected_closed+1` |

## 4. 线程安全、异常与连接所有权

### 4.1 并发模型

- 所有共享状态（`_jobs` 队列、`_active`、`_closed`、计数器、`_counters`）由一把 `threading.Condition`（底层 `threading.Lock`）保护；入队的"是否关闭 + 是否满 + append"在同一临界区原子完成，不会超卖。
- 容量判定：`in_flight = active + len(jobs)`；`in_flight >= max_workers + max_queue` 即拒绝。`max_queue=0` 时任何 worker 都在忙就立刻拒绝；队列不会无限增长。
- 每个任务有独立 `_Job`（函数、args、kwargs、预算、waiter、loop），参数/结果互不串线；测试同时提交 6 个带不同 tag 的查询验证返回一一对应、`max_active <= 2`、线程数不超过 2。
- waiter 是 `loop.create_future()`；worker 通过 `loop.call_soon_threadsafe(...)` 交付结果/异常；若事件循环已关闭则静默丢弃（不会在已关闭的 loop 上 `set_result`）。`run()` 超时/取消在事件循环线程内调用 `_abandon`，取消 waiter。
- 运行中的 worker 执行完毕若发现已被放弃（`abandoned` 或 waiter 已取消/已完成），不递送结果，也**不保留**结果引用；空闲 worker 的 `job` 局部变量被清 `None`。
- 单测用 `weakref` 验证：`await runner.run(history.query_samples, ...)` 返回后删除 owner，`gc.collect()` 后对象可被回收 → runner 没有在任务完成后继续持有 History/Store 对象。

### 4.2 异常透传

- `_execute` 用 `except BaseException as exc` 捕获查询函数异常，设置到 waiter；`run()` 中 `waiter.result()` 原样重抛同一异常对象（测试 `assertIs` 验证 identity），栈会附加事件循环侧帧。
- runner 自己的超时判定不是靠捕获 `TimeoutError`：`asyncio.wait({waiter}, timeout=...)` 只在 waiter **未完成**时返回空 done；因此查询自己抛的 `TimeoutError` 会走正常结果路径原样抛出，`timed_out` 不增加（测试覆盖）。
- `HistoryNotFoundError` / `HistoryValidationError` / 普通 `ValueError` / 自定义异常均不包装、不映射成 runner 异常；HTTP 映射留给 `history_local`（建议 diff 中仍为 404/422/500）。

### 4.3 Store / History 连接

- runner **不导入 `history` / `store` / `sqlite3`**，不打开、不持有、不关闭任何连接；`close()`/`aclose()` 只操作自己的队列与线程。
- 被提交的 `History` 方法会沿用 `History._conn()` 既有行为：在**当前 worker 线程**惰性打开同一 SQLite 文件的伴随连接（`timeout=5.0`、`busy_timeout=5000`、尝试 WAL），按线程缓存。默认 2 个 worker 最多额外 2 条伴随连接，随 worker 线程存活；线程退出时 thread-local 引用释放（CPython 下随后由引用计数/GC 关闭），但 runner **不会**显式调用 `History.close()` / `release_thread_connection()`。若需要确定性释放，可在后续给 runner 加 worker-exit hook 调 `history.release_thread_connection()`（本次未实现，以免 runner 触碰连接生命周期）。
- 单测用 `check_same_thread=False` 的内存 SQLite + 假 History：查询后以及 `runner.aclose()` 后连接仍可 `SELECT`、假 `close()` 调用次数为 0。
- `Store`/`History` 始终由 `Workbench`/lifespan 所有者关闭；建议接入把 `await history_runner.aclose(...)` 放在 `bench.history.close()` 与 `store.db.close()` **之前**（见 §5）。

### 4.4 关闭语义

- `close()` / `aclose()` 幂等；第一次调用后 `closed=True`，新 `run()` 立刻 `HistoryQueryClosed`。
- 排队任务在关闭开始时被清空并收到 `HistoryQueryClosed`（不是 `CancelledError`）；运行中任务继续执行并仍把结果交付给原等待方（因此 `Grace` 内完成的运行中请求不会变成 503）。
- `aclose(wait=True)` 每 ≤5 ms `await asyncio.sleep` 轮询线程存活，**不阻塞事件循环**（测试用 ticker 验证关闭等待期间事件循环仍在跑）；`close(wait=True)` 是同步 `thread.join`，在事件循环线程调用会阻塞循环，请优先用 `aclose`。
- grace 到期返回 `False`：runner 仍保持关闭并拒绝新请求，运行中的线程继续收尾；可再次 `await runner.aclose(...)` 等待。**应用关停时若返回 `False` 后立刻 `store.db.close()`，残留 worker 可能仍在使用其线程伴随连接**；建议记录告警/延长 grace/监控。这是 shutdown 风险之一（§6）。
- `wait=False` 只做"开始关闭 + 清理队列"并立即返回 `_stopped()` 的当前值（通常 `False`，除非线程已退出）。之后仍可再调用 `aclose` 等待。
- worker 线程为 `daemon=True`：即使 History 解析卡死导致 `aclose` 超时返回，也不会阻止解释器退出（不会出现 `ThreadPoolExecutor` 非 daemon 线程在 atexit 无限 join 的问题）。

## 5. 建议接入 `app.py`（未实际修改）

> 以下只是**建议 diff**，本原型没有改 `app.py`。基线：2026-12-16 03:59:40 的 `app.py`（SHA-256 `26a882aa…c28d2`）；`git -c core.autocrlf=false apply --check` 通过，临时副本 `py_compile` 通过。若行号漂移，按内容匹配。

### 5.1 最小接入 diff

```diff
--- a/gateway/smartcar_debug/app.py
+++ b/gateway/smartcar_debug/app.py
@@ -20,6 +20,10 @@
 
 from . import __version__
 from .history import HistoryNotFoundError, HistoryValidationError
+from .history_query_runner import (
+    HistoryQueryClosed, HistoryQueryQueueFull, HistoryQueryRunner,
+    HistoryQueryTimeout, QueryBudgetExceeded, estimate_history_samples,
+)
 from .index import MAX_ARTIFACT, MAX_INDEX
 from .mock import MockTransport, demo_index
 from .remote import RemoteHTTPError, RemoteTransport
@@ -70,11 +74,18 @@
 
     @asynccontextmanager
     async def lifespan(app):
-        nonlocal store, edge_id, bench
+        nonlocal store, edge_id, bench, history_runner
         store = Store(settings.data_dir)
         app.state.store = store
         bench = Workbench(settings, store, instance_id)
         app.state.bench = bench
+        history_runner = HistoryQueryRunner(
+            max_workers=2,
+            max_queue=8,
+            default_timeout=15.0,
+            default_max_query_samples=100_000,
+        )
+        app.state.history_runner = history_runner
         edge_id = settings.edge_id or store.get("edge_id")
         if settings.mode == "edge" and not edge_id:
             edge_id = uuid4().hex
@@ -97,6 +108,8 @@
         try:
             yield
         finally:
+            if history_runner is not None:
+                await history_runner.aclose(wait=True, timeout=5.0)
             worker.cancel()
             if log_worker:
                 log_worker.cancel()
@@ -121,6 +134,7 @@
     app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
     store = None
     bench = None
+    history_runner = None
     parse_gate = asyncio.Lock()
     instance_id = uuid4().hex
     edge_id = settings.edge_id
@@ -373,21 +387,37 @@
             result["device_id"] = unit.key
         return result
 
-    def history_local(function, *args, **params):
-        """Call a local History query with the documented HTTP error mapping.
+    def history_probe(**params):
+        """Cheap estimate for *wide* sample/stats queries (no MCAP parse)."""
+        return estimate_history_samples(bench.history, **params)
+
+    async def history_local(function, *args, sample_probe=None, **params):
+        """Run a local History query on the bounded worker pool.
 
         Only explicit not-found/validation exceptions are mapped (404/422).
         SQLite/IO/RuntimeError and unexpected plain ValueError are left to the
         ASGI server as 500, so internal faults are never disguised as 422.
+        Runner-level failures carry a structured detail:
+        504 timeout / 422 sample budget / 429 queue full / 503 closed.
         """
 
         try:
-            return function(*args, **params)
+            return await history_runner.run(function, *args,
+                                            sample_probe=sample_probe, **params)
         except HistoryNotFoundError as exc:
             detail = exc.args[0] if exc.args else "找不到录制历史"
             raise HTTPException(404, str(detail)) from exc
         except HistoryValidationError as exc:
             raise HTTPException(422, str(exc)) from exc
+        except HistoryQueryTimeout as exc:
+            raise HTTPException(504, exc.to_dict()) from exc
+        except QueryBudgetExceeded as exc:
+            raise HTTPException(422, exc.to_dict()) from exc
+        except HistoryQueryQueueFull as exc:
+            raise HTTPException(429, exc.to_dict(),
+                                headers={"Retry-After": "1"}) from exc
+        except HistoryQueryClosed as exc:
+            raise HTTPException(503, exc.to_dict()) from exc
 
     @app.post("/api/v1/devices/{device_id}/reconnect")
     async def reconnect_device(device_id: str, request: Request):
@@ -668,7 +698,7 @@
         remote = await history_remote("history/sessions", params)
         if remote is not None:
             return remote
-        return history_local(bench.history.list_sessions, **params)
+        return await history_local(bench.history.list_sessions, **params)
 
     @app.get("/api/v1/history/sessions/{session_id}")
     async def history_session(session_id: str, request: Request, device_id: str = ""):
@@ -677,7 +707,7 @@
         remote = await history_remote("history/sessions/" + quote(session_id, safe=""), params)
         if remote is not None:
             return remote
-        return history_local(bench.history.get_session, session_id)
+        return await history_local(bench.history.get_session, session_id)
 
     @app.get("/api/v1/history/segments")
     async def history_segments(request: Request, device_id: str = "", build_id: str = "",
@@ -695,7 +725,7 @@
         remote = await history_remote("history/segments", params)
         if remote is not None:
             return remote
-        return history_local(bench.history.list_segments, **params)
+        return await history_local(bench.history.list_segments, **params)
 
     @app.get("/api/v1/history/samples")
     async def history_samples(request: Request, device_id: str = "", build_id: str = "",
@@ -717,7 +747,8 @@
         remote = await history_remote("history/samples", params)
         if remote is not None:
             return remote
-        return history_local(bench.history.query_samples, **params)
+        return await history_local(bench.history.query_samples,
+                                   sample_probe=history_probe, **params)
 
     @app.get("/api/v1/history/events")
     async def history_events(request: Request, device_id: str = "", build_id: str = "",
@@ -742,7 +773,7 @@
         remote = await history_remote("history/events", params)
         if remote is not None:
             return remote
-        return history_local(bench.history.query_events, **params)
+        return await history_local(bench.history.query_events, **params)
 
     @app.get("/api/v1/history/params")
     async def history_params(request: Request, device_id: str = "", build_id: str = "",
@@ -758,7 +789,7 @@
         remote = await history_remote("history/params", params)
         if remote is not None:
             return remote
-        return history_local(bench.history.query_params, **params)
+        return await history_local(bench.history.query_params, **params)
 
     @app.get("/api/v1/history/stats")
     async def history_stats(request: Request, device_id: str = "", build_id: str = "",
@@ -777,7 +808,8 @@
         remote = await history_remote("history/stats", params)
         if remote is not None:
             return remote
-        return history_local(bench.history.stats, **params)
+        return await history_local(bench.history.stats,
+                                   sample_probe=history_probe, **params)
 
     @app.get("/api/v1/recordings/{filename}")
     async def download_recording(filename: str, request: Request):
```

接入要点：

- 7 条路由的 `return history_local(...)` 全部改 `return await history_local(...)`；漏掉 `await` 会把协程对象交给 FastAPI，可能直接 500/序列化错误。
- `history_local` 仍是唯一的本地错误映射点：404/422 原有行为不变；runner 级 504/422/429/503 用 `exc.to_dict()` 作为 `HTTPException.detail`。**这是新的结构化 detail 形状**：现有前端/Codex/测试若假定 `detail` 一定是字符串，需要兼容（或者在上线前把 detail 改成 `str(exc)` 并另加 header/字段）。
- 远端代理分支 `history_remote` **完全不动**：Host 代理 Edge 时仍先走它；Edge 返回 504/429 等时 Host 现有的状态码/detail 透传逻辑会继续保留（429/504 不会再被折叠成 409）。Host 本地查询才由 runner 执行。
- 构造参数 `default_max_query_samples=100_000` 是**建议起点，不是实测结论**；若担心兼容性可先设 `None`，或只对 `samples`/`stats` 显式传预算（见 §6 的回退）。
- `history_probe` 只在 `samples` / `stats` 两条路由传入；宽查询（无样本级过滤）会先做廉价预检；带 `var_key`/时间/调用点过滤的查询预检自动跳过。
- lifespan 中先 `await history_runner.aclose(wait=True, timeout=5.0)`，再取消后台任务、停 Recorder、`bench.history.close()`、`store.db.close()`。若 aclose 返回 `False`（5 秒内运行中查询仍未收尾），建议至少记录日志（当前 diff 没加日志，见 §6）。
- `default_timeout=15.0` 意味着任何本地 History 查询（含 sessions/segments/events 这类通常很快的查询）超过 15 秒都会收到 504；需要按真实 Edge 录制规模调参。

### 5.2 可选：把预算透出到 HTTP 查询参数（仅 `samples`/`stats`）

如果希望客户端可以按请求指定预算，而不是只用 runner 默认值，可在这两条路由签名加 `max_query_samples: int | None = None, timeout_ms: int | None = None`，然后：

```python
        budget = {}
        if max_query_samples is not None:
            budget["max_query_samples"] = max_query_samples
        if timeout_ms is not None:
            if timeout_ms <= 0:
                raise HTTPException(422, "timeout_ms 必须为正整数")
            budget["timeout"] = timeout_ms / 1000.0
        return await history_local(bench.history.query_samples,
                                   sample_probe=history_probe, **budget, **params)
```

注意：`budget` 不要塞进 `params`（否则会被当成 History 参数）；`history_local` 的 `**params` 会把 `timeout`/`max_query_samples` 绑定到 `runner.run` 的保留关键字。客户端可传比默认值更大的预算（当前无上限校验，是否允许由产品/接口层决定）；`timeout_ms > 15_000` 相当于放宽默认超时。这个 HTTP 改动**没有**包含在 §5.1 最小 diff 里，也未测试。

## 6. 默认值、调参、风险与回退

### 6.1 建议初始值（Edge / 香橙派）

| 配置 | 建议 | 理由/风险 |
| --- | --- | --- |
| `max_workers` | `2`（极小草台可 `1`） | 2 个并发解析最多把 2 个核/线程占住；仍可能和采样/日志/HTTP 抢 CPU。1 更保守但慢查询串行化、排队更容易满 |
| `max_queue` | `8` | 在途上限 10；足够普通桌面并发，超载时快速失败（429） |
| `default_timeout` | `15.0` s | 小于常见客户端/代理 30 s 超时；大录制上的合法查询可能超过 15 s → 504，需要按实测调大 |
| `default_max_query_samples` | runner 默认 `None`；**建议接入 `100_000`** | 不是实测值；超限 422。100k 原始样本能挡住"全量扫描"类请求，但单段 `read_mcap` 峰值不受它约束；若正常图表请求大量 422，调大（如 `200_000`）或先 `None` |
| `sample_probe` | 传给 samples/stats | 只对宽查询生效；没有样本级过滤时估算偏高 → 可能提前拒绝预算边缘的宽查询 |
| shutdown grace | `5.0` s | 超过则 `aclose` 返回 `False`；之后 `store.db.close()` 与仍在运行的 worker 存在竞态（见下） |

### 6.2 风险清单

1. **超时 ≠ 停止解析**：运行中任务继续占用 worker 和 CPU/内存直到 History 返回；若真实 MCAP 解析极慢或死循环，2 个 worker 可被长期占满，后续请求排队/429，但事件循环仍不被阻塞。daemon 线程保证进程可退出。
2. **`max_query_samples` 不是峰值内存硬上限**：`read_mcap(keep_samples=True)` 整段载入样本 dict 后才过滤；单个超大分段或 `include_corrupt/incomplete` 场景仍可能先 OOM/长时间 GC。真正内存上限需要 streaming/协作预算（改 `history.py`）。
3. **预检估计可能误拒宽查询**：它用分段索引 `samples` 总和；活跃/未登记段可能低估（交由结果检查兜底），无过滤宽查询的估计包含所有变量、所有会话，可能高于真实 `raw_total`。带 var/time/site 过滤时已自动跳过预检。
4. **样本预算语义是 `raw_total`/`samples.count`**：`max_points` 降采样后的 `total` 小不代表 `raw_total` 小；因此 `max_points` 不能替代 `max_query_samples`。反之若客户端只要降采样结果，也可能因 `raw_total` 大而收到 422；这是有意的内存保护方向。
5. **全局队列，无按客户端公平性**：一个客户端可填满 10 个在途位；没有 per-client 限流/优先级；`stats` 未暴露为 HTTP 指标（仅 Python 可读 `app.state.history_runner.stats()`）。
6. **结构化 HTTP detail 变更**：504/422/429/503 的 `detail` 是 dict（`code`/`message`/...），不再是字符串；现有前端/Codex/测试可能只渲染字符串。需要回归或改为字符串。
7. **排队等待计入超时**：高负载下排队请求可能在开始前就 504；这是预期保护，但客户端应能区分 `phase="wait"`。若要"执行时间预算"而非"端到端预算"，需另行调整语义/增加参数。
8. **shutdown 竞态**：`aclose` grace 到期后仍可能有运行中 worker；随后 `bench.history.close()`（只关当前线程伴随连接）和 `store.db.close()` 会关闭主连接；worker 的线程伴随连接可能仍在使用同一 SQLite 文件。建议监控 aclose 返回值、不要在不等待的情况下强杀；长期可考虑在 history 侧提供可中断读取。
9. **线程伴随连接**：默认 2 个 worker 各保留一条 History 线程本地 SQLite 伴随连接直到线程退出；runner 不显式关闭。若进程内频繁重建 runner 而不关闭，会积累线程/连接。
10. **默认值未经性能/真机验证**：15 s、100k、2 worker、8 队列都是保守起点；没有基准数据、没有 OrangePi ARM 实测、没有并发压力/内存曲线。
11. **Host→Edge 代理**：本原型只影响 Edge（或 Host 本地）执行查询；Host 代理层超时仍由既有 `httpx` 客户端超时控制。Edge 返回 429/504 经 Host 透传的端到端行为尚未真实测试。
12. **单进程**：不是多进程隔离/内存限额；同一进程里 worker 的 CPU/内存仍与网关共享。仅线程级隔离。

### 6.3 回退

- 还没接入：零影响，删除 3 个新文件即可（不影响现有 import）。
- 已接入但样本预算导致 422：把构造的 `default_max_query_samples` 改 `None`（或去掉 `sample_probe`/预算传参），保留异步+超时+有界队列；必要时把 `default_timeout` 调大或设 `None`（只剩并发/队列约束）。
- 关闭顺序：若 `aclose` 容易超时，放宽 grace、在关闭前不再接收请求，或把运行中任务改为按历史调用耗时调大超时；不要直接 `close(wait=False)` 后立刻关 store。
- 重新同步 `app.py` 后按 §5.1 的上下文重新生成 diff；不要机械按行号 patch。

## 7. 测试与验证证据

### 7.1 已运行

环境：本机 Windows；可用解释器

- `C:\Users\cuberforever\.dsh\dsh-runtimes\dsh-primary-runtime\dependencies\python\python.exe`（Python 3.12.14）
- `C:\Users\cuberforever\miniconda3\python.exe`（Python 3.13.11）

命令（仓库根目录；纯标准库，无需安装依赖、不触 MCAP/串口/板子/网络）：

```powershell
python -m unittest tests.test_history_query_runner -v
```

结果：**36 tests, OK**（3.12 约 1.4 s；3.13 约 1.7 s）。

测试类 | 项数 | 覆盖
--- | --- | ---
`SampleEstimateTests` | 5 | 分页（500/页）与过滤参数转发、带样本级过滤时返回 `None` 跳过、非法 `samples` 计数处理、空历史、错误传播
`RunnerConfigTests` | 3 | 默认值（workers=2 / queue=8 / timeout=15 / max_samples=None）与容量、非法构造参数、同步上下文管理器
`RuntimeExceptionTests` | 8 | 正常异步结果/参数转发/不阻塞事件循环、非法预算、异常原样透传、查询自抛 `TimeoutError` 不误判、并发上限与结果隔离、weakref 不持有 owner + 不关闭 SQLite、默认值及显式 `None` 覆盖
`QueueTimeoutCancelTests` | 6 | 队列满结构化拒绝（含 `max_queue=0` 无等待位）、运行中/排队中 timeout、运行中/排队中取消及 worker 恢复、失败任务不执行/容量释放
`BudgetTests` | 8 | 结果超限/未超限（不修改返回值）、从 `raw_total`/`samples.count`/`samples`/顶层 list 提取、预检提前拒绝、预检不足后结果检查、probe 异常/非法值回退、未配置预算不检查
`ShutdownTests` | 6 | 关闭后拒绝新查询与幂等、`aclose` 清理排队但让运行中完成、`aclose` 等待期间不阻塞事件循环、grace 超时返回 `False` 后再次等待、`aclose(wait=False)` 不杀运行中查询、异步上下文管理器

关键断言：

- 事件循环响应：worker 被 `threading.Event.wait` 阻塞期间，asyncio ticker 仍递增 ≥3 次，`asyncio.sleep(0.01)` 正常返回；`aclose` 等待期间同样有 ticker。
- 排队超时/取消：mock 函数调用记录为空 → 未执行的排队任务不会"稍后偷偷跑"；容量立即释放可再提交。
- 运行中超时/取消：调用方立即得到 `HistoryQueryTimeout` / `CancelledError`，`active` 仍为 1，释放 gate 后 worker 恢复、能继续执行下一个查询；结果未递送。
- 结构化错误：`to_dict()` 含 `code`/`message`/`operation`/`budget`/`limit`/`observed`/`phase`/`field`（timeout 还含 `timeout`/`elapsed`）；队列满含 `max_workers`/`max_queue`/`in_flight`。
- 异常透传：自定义异常、`HistoryNotFoundError`、`HistoryValidationError`、`ValueError` 均为同一异常对象；查询自抛 `TimeoutError` 不是 `HistoryQueryTimeout`。
- 预算检查不会改变 History 返回值：未超限时 `assertIs(result, payload)`；超限时原始 payload deepcopy 相等；预检超限时查询函数根本没被调用；probe 故障/非法返回会 WARNING 并回退结果检查。
- 不持有/不关闭：weakref owner 可被 GC；runner 关闭后 SQLite 连接仍可 `SELECT`；假 `History.close()` 调用次数为 0。

### 7.2 建议 lead 在安装 FastAPI 依赖的环境补跑

本子 Agent 环境里可用的 Python 3.12/3.13 都没有安装 `fastapi`/`httpx`（仓库的 `requirements-verified.txt` 列了它们，但未安装到这两个解释器，`python` 也不在 PATH）；因此**没有运行现有 FastAPI/TestClient 套件**，也没有对建议 diff 做路由级验证。建议：

1. 应用 §5.1 diff（先 `git apply --check`；当前基线可应用）。
2. 跑现有 `tests/test_history*.py`、`test_api_contract*.py`、`test_recording_round3.py` 等；确认原有 404/422 状态不变；新增/调整对 429/504/结构化 `detail` 的断言。
3. 用真实（或临时合成）录制补测：`query_samples`/`stats` 正常返回结构完全不变；`raw_total > max_query_samples` → 422；`var_key` 过滤查询不被预检误拒；慢查询期间 `/api/v1/latest`（或等价轻量路由）延迟不飙升。

### 7.3 明确未验证

- 真实 MCAP/真实 `History` 通过 runner 的集成（本任务按约定只用假查询函数；runner 未 import history）。
- Edge/香橙派上的事件循环延迟、CPU/内存曲线、最大可承受录制规模、100k/15s 默认值是否合理。
- 真机/板端、Host→Edge→E18 远程历史查询、E18 固件（未改，也未测试）。
- 建议 diff 的路由级行为、HTTP 状态码/结构化 detail 在现有前端/Codex/测试中的兼容性。
- `read_mcap` 单段峰值内存、超时后在后台继续解析的实际资源影响、长期运行线程伴随连接释放行为。
- 多进程/多实例、per-client 公平性、非法/恶意参数对 probe 的影响（probe 异常会回退正常查询，由 History 校验兜底）。

## 8. 后续建议（不在本次范围）

1. 在 `history.py` 的 `_scan`/`read_mcap` 增加协作式样本预算/取消检查点（或流式读取 + 分段回调），才能把 `max_query_samples`/timeout 变成**解析中途**可中断、内存有界的硬约束；本 runner 的 API 可作为其上层。
2. 把 `HistoryQueryRunner.stats()` 接入健康/观测接口或日志（超时率、队列满、abandoned_running、aclose grace 失败告警）；当前仅 Python 侧可读。
3. 若需要查询中途释放线程伴随连接，增加 worker-exit hook 调 `bench.history.release_thread_connection()`；或由 History 自己管理 worker 线程连接池。
4. 用真实数据压测后确定 `max_workers`/`max_queue`/`default_timeout`/`default_max_query_samples`，并考虑按设备/客户端限流。
5. 前端/Codex 适配结构化 `detail`；若暂不适配，可先返回字符串 detail（保留 `code` 在响应头或另行约定）。
