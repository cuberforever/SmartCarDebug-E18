> **历史原型**  本文记录早期 SPI 方案。1.3.0 的 SPI 实现每次片选交换一个 512 字节全双工槽，两种线格式不兼容。接入新硬件请按 [MCU 链路指南](porting/mcu-links.md) 操作。

# SPI 回退传输原型（主机侧）

> 状态：**仅主机侧独立原型，已落盘并通过离线测试；未接入 Workbench、未实现 MCU 从机、未连接真实硬件。**
> 工作目录：`D:\work\SmartCarDebug-E18`。本次只新增
> `gateway/smartcar_debug/spi_transport.py`、`tests/test_spi_transport.py`、`docs/SPI传输原型.md`；
> 未修改任何现有源码、测试、前端或 `E18/` 目录，未 Git commit，未改动 `/boot`。

## 1. 目标与结论

`SpiTransport` 为“串口不可用时的 SPI 回退”提供可独立测试的主机侧适配原型：

- 用**固定 512 字节槽 + 长度前缀 + CRC16 + CS 边界 + 序号**替代 agent-v2 的 COBS 字节流定界；
- 复用 agent-v2 的命令号、负载布局、Frame 校验与 ACK 状态语义，不修改 `protocol/agent-v2.txt`；
- 默认采用 **split 时序**（两条 CS、两次 512B `xfer`、中间可配置 `turnaround_gap_s`），让 RT1064 从机在两条 CS 之间解析请求并准备响应，避免“同一 CS 连续 1024B 内实时应答”的时序风险；
- 给出低/中两档降级预算常量：保留读值、短录与“写参数必须 ACK”，关闭图像、高率 VOFA、长录、LOG 流与 LOG 洪泛；
- 所有测试只使用 fake 后端 / fake 从机 / fake `spidev` 模块，不访问 `/dev/spidev*`，不连接真实 SPI 硬件。

**不包含**：MCU 从机固件、LPSPI/DMA 驱动、Workbench 接入、能力协商（`LINK_CAPS`/`LINK_SET`）、图像/LOG/主动采样协议适配、真实板端吞吐与时序验证。详见第 9、10 节。

## 2. 角色、连线与板端事实

| 角色 | 设备 | 说明 |
| --- | --- | --- |
| SPI master | Linux/Edge 主机（OrangePi 一类）经 Linux `spidev` | 唯一产生 SCK 与 CS 的一方，所有请求由主机发起；原型运行在主机 Python 侧 |
| SPI slave | E18 / RT1064 | 只需被动接收 512B 槽并在响应相位把 512B 槽放到 MISO；不主动发起传输 |

- 线序假设：SCK、MOSI（主机→从机）、MISO（从机→主机）、CS（低有效，每片选一条）。四线标准 SPI，无额外 ready/IRQ 线进入本原型（`SpiBackend.ready()` 只是可选的主机侧探针，默认打开后恒为 True）。
- 字长/位序：**8-bit，MSB-first**；**SPI mode 0（CPOL=0, CPHA=0）**为默认与验证假设。`SpiConfig.mode` 可配 0–3，但其它 mode 的从机行为**未验证**。
- `spidev` 没有独立的片选参数：打开 `/dev/spidev<bus>.<device>` 即选定一条片选，因此 `SpiConfig.device` **就是片选号**，`chip_select` 是只读别名。`spidev.xfer2()` 在每次调用期间保持 CS 有效，调用返回即释放 CS。
- 主机侧不要求 MOSI 回显，也不解析请求相位的 RX；从机在响应相位必须把准备好的响应槽完整放到 MISO。单条 CS 内只允许一个槽（split），不把 SPI 当字节流做逐字节读取/重同步。

### 2.1 板端当前事实（截至本次交付）

以下由 lead 在板端核对，本原型未改动任何板端配置：

- 当前 `/dev/spidev*` **不存在**，所以原型现在不能在这块板上直接打开 spidev；本次没有运行任何真实 SPI 传输。
- `spi0.0` 是 **spi-nor 启动 NOR**（启动介质），**不要使用**。
- `spi@2543000` 下有 `spidev@0`、`spidev@1` 节点；overlay `sun60i-a733-spi3-cs0-cs1-spidev.dtbo` **已安装但未启用**；`CONFIG_SPI_SPIDEV=y` 已配置。
- 需要**启用该 overlay 并重启**后，再确认 `/dev/spidev*` 实际枚举出来的 bus/device 编号与节点对应关系（overlay 名称含 `spi3`，但启用前不把 bus 号硬编码进默认配置；默认 `SpiConfig()` 只是 `bus=0, device=0` 的通用默认值，**不要**据此直接打开 `spi0.0`）。本任务不改 `/boot`。
- 启用 overlay 前应先确认不会与 spi-nor 使用的 `spi0.0` 冲突；启用、重启、节点核对、权限（`/dev/spidev*` 属组/udev 规则）与实际接线均属**硬件待验证项**。

## 3. 事务时序：split 默认，single 可选

### 3.1 槽交换（slot exchange）

一次逻辑“槽交换”由主机请求槽与从机响应槽组成。**默认 `turnaround_mode="split"`** 把它拆成两条 CS：

```text
CS  ─┐   ┌─────────────────────────────┐   ┌──────────────────────────────┐
     └───┘                             └───┘                              └──
        [ 512B 请求槽 (MOSI) ]              [ 512B 全零占位 (MOSI) ]
        RX 忽略                              从机在同一周期由 MISO 输出
                                             512B 响应槽
        |<--- 请求 CS：xfer2(512B) --->| gap |<--- 响应 CS：xfer2(512B) --->|
                                         ^
                               turnaround_gap_s，默认 1ms
```

1. 主机 `backend.xfer(request_slot)`：一次 `xfer2` 发送 512B 请求槽（`SPI_SLOT_REQUEST` 或续传 `SPI_SLOT_CONTINUE`），CS 拉低 512B 后释放；返回的 512B RX **只校验长度，内容忽略**。
2. 主机等待 `SpiConfig.turnaround_gap_s` 秒（默认 `0.001`，可配 `0..1`；0 表示不等待）。RT1064 可在第一条 CS 结束后用中断/轮询收完请求、校验 CRC、准备响应槽并装入 TX FIFO/DMA。
3. 主机 `backend.xfer(SPI_DUMMY_SLOT)`：再次 `xfer2` 发送 512B 全零占位（新的 CS），同时由 MISO 读回从机准备好的 512B 响应槽。CS 结束后释放。
4. 主机解析响应槽：type 必须为 `RESPONSE`，seq 必须等于本次尝试序号；若 `MORE` 置位，再发一次 `CONTINUE` 槽交换取下一片（见第 4.4 节）。

**默认值**：`turnaround_mode="split"`、`turnaround_gap_s=0.001`。1ms 是原型初值，用来覆盖 RT1064 软件在两条 CS 之间解析请求、算 CRC、准备响应所需时间；**未经真机测量**，应以从机 ISR/解析实测时延为调整依据：不够就调大（每次槽交换都多等一个 gap），足够则可减小。

### 3.2 可选 single 模式

`turnaround_mode="single"` 时，一次槽交换 = 一次 `xfer2(1024B)`、一条 CS：

```text
CS  ─┐                                                               ┌──
     └───────────────────────────────────────────────────────────────┘
        [ 512B 请求槽 (MOSI) ][ 512B 全零占位 (MOSI) ]
        RX 前 512B 忽略         RX 后 512B = 响应槽 (MISO)
        |<------------------- 一次 xfer2(1024B) ------------------->|
```

从机必须在请求槽接收期间/第二段 512B 时钟开始前就备好响应槽（同 CS 实时应答）。对 RT1064 LPSPI 软件从机这基本不可行（请求尚在移位时无法完成解析、CRC 和响应准备），因此 **single 只作为硬件/DMA 能保证同 CS 应答时的可选模式**，默认不用；single 模式下 `turnaround_gap_s` 不生效。两种模式的槽格式、CRC、分片、重试语义完全相同，仅 CS 时序不同。

### 3.3 约束汇总

- 一次后端 `xfer` 就是一条 CS；split 下一次槽交换是 2 次后端 `xfer`，single 是 1 次。传输层不会把一次 `xfer` 拆成多次片选调用。
- 请求槽**永不跨槽/跨事务**（v2 帧 ≤486B ≤ 500B 槽负载容量）。
- 响应槽可以分片：每个分片（含首片）各走一次独立槽交换；最多 4 个响应槽。不存在跨请求的字节拼接、无字节流读取循环、无 COBS 定界扫描。
- 设备不能在任意时刻主动推送异步帧；从机只能在响应相位回复当前请求的响应槽。`GROUP_SAMPLE`、`IMAGE_CHUNK`、`LOG_EVENT` 等推送不属于本原型语义。

## 4. 线格式

所有多字节整数均为**小端（LE）**。槽固定 **512 字节**；负载内嵌的 agent-v2 逻辑帧也沿用其小端约定。

### 4.1 槽头（12 字节）与负载

| 偏移 | 长度 | 字段 | 取值 / 说明 |
| ---: | ---: | --- | --- |
| 0 | 2 | `magic` | ASCII `"SP"` = `0x53 0x50` |
| 2 | 1 | `version` | 槽格式版本，当前 `0x01` |
| 3 | 1 | `type` | `1=REQUEST`（主机请求/续传首槽）、`2=RESPONSE`（从机应答）、`3=CONTINUE`（主机续传请求） |
| 4 | 1 | `flags` | 仅 bit0=`MORE`（仅 `RESPONSE` 可置位）；其它位必须为 0 |
| 5 | 1 | `reserved` | 必须为 `0x00` |
| 6 | 2 | `seq` | 槽序号 u16 LE；每次主机尝试递增，同一逻辑请求的续传复用本次 seq |
| 8 | 2 | `payload_len` | 负载字节数 u16 LE，范围 `0..500` |
| 10 | 2 | `crc16` | CRC-16/CCITT-FALSE，u16 LE；覆盖 `slot[0:10] + payload` |
| 12 | `payload_len` | `payload` | 见 4.2；其余到 512 为 padding |
| 12+len | `500-len` | `padding` | 发送方**零填充**；接收方忽略，不参与 CRC |

- 槽总长固定 512；`payload_len` 上限 `SPI_SLOT_PAYLOAD_MAX = 500`，等于 12B 槽头 + ≤486B 的 v2 逻辑帧 + 余量。
- 发送方 padding 必须为 0；测试 fake 从机会严格检查主机请求槽 padding（零）；接收方不检查 padding 内容（容忍从机 DMA 缓冲区残留），也不把它纳入 CRC。

### 4.2 CRC-16/CCITT-FALSE

| 参数 | 值 |
| --- | --- |
| 多项式 | `0x1021` |
| 初值 | `0xFFFF` |
| 输入/输出反射 | 否 / 否（refin=false, refout=false） |
| 输出异或 | `0x0000` |
| 校验值 | `crc16_ccitt_false(b"123456789") == 0x29B1` |
| 覆盖范围 | `slot[0:10] + payload[12 : 12+payload_len]`（即前缀 10 字节 + 负载；**不含** CRC 自身与 padding） |
| 存放 | `slot[10:12]`，u16 LE |

主机侧实现 `crc16_ccitt_false()` 用查表法；测试用独立的逐位参考实现与标准向量交叉验证。

### 4.3 负载 = 去 COBS 的 agent-v2 逻辑帧

槽负载**恰好**是一个完整 agent-v2 逻辑帧，但**不是**字节流上的 COBS 帧：

```text
payload = <BBHH> 头 + v2 payload
          version=2 (1B) | command (1B) | sequence u16 LE | payload_len u16 LE | payload (≤480B)
```

- 总长 = `6 + len(payload)` ≤ `6 + 480 = 486` 字节，可放入 500B 槽负载容量。
- v2 帧的 `sequence` 必须等于槽 `seq`；`version` 必须为 2；`len(raw) == 6 + payload_len`，由现有 `agent_protocol.parse_frame()` 校验。
- **不放 COBS 编码与 `0x00` 定界符**：SPI 已有 CS + 固定槽长 + 长度前缀 + CRC，不需要 COBS 的零定界；槽内逻辑帧就是 `build_frame()` 去掉 COBS 后的 `<BBHH>+payload` 原始字节。主机侧实现为 `wire.build_frame(...)` → 去尾部定界 → `wire.cobs_decode(...)`；接收侧直接 `wire.parse_frame(raw)`。
- 一块恰好一个 v2 帧，**不允许**一块多帧；请求不跨槽；响应分片是在**槽位层**把同一个 v2 帧的字节切开，拼接后仍只解析一个 v2 帧（见 4.4）。
- 请求负载上限 480B（`wire.V2_PAYLOAD`）；`xfer(..., payload=...)` 超过 480B 在主机侧直接拒绝，不产生 SPI 事务。

示例：PING（15）seq=1 的主机请求槽前 18 字节为

```text
53 50 01 01 00 00 01 00 06 00 67 00 | 02 0f 01 00 00 00 | 00 ...（剩余 494 字节零填充）
^magic ^ver ^type=REQUEST ^flags=0 ^reserved=0 ^seq=1 ^len=6 ^crc=0x0067 ^v2: ver=2 cmd=15 seq=1 len=0
```

### 4.4 响应分片（`MORE` + `CONTINUE`）

- 首片由 `REQUEST` 槽交换的响应槽返回，`RESPONSE` 槽带 `MORE=1` 表示后面还有分片。
- 主机收到 `MORE=1` 后发送 `CONTINUE` 槽（type=3，同一 seq，`payload_len=0`，flags=0）做下一次槽交换（split 下仍是“请求 CS + gap + 响应 CS”两次 xfer）；从机在响应槽给出下一片，直到某片 `MORE=0`。
- 每片独立校验：槽魔数/版本/类型/flags/reserved/长度/CRC/seq + v2 序号；任何一片坏 CRC 或序号不符，**丢弃整轮已收分片**，按重试规则重新发 `REQUEST`（新 seq），不从半截继续拼。
- 最多 **4 个响应槽**（`SPI_MAX_RESPONSE_SLOTS = 4`）；超限抛 `SpiFramingError(kind="fragments")`（可重试，计 `bad_frames`）。
- 启用的 v2 帧最长 486B，可放 1 个槽；分片能力是为未来更长应答/更小槽留的协议能力，当前 fake 从机测试会强制拆成 2–5 片验证。请求侧不支持分片。
- 分片是**明确编号的槽序列**，不是字节流：不存在“半个槽留在缓冲区等下一次补齐”的路径。

### 4.5 解码检查顺序

`decode_slot()` 按以下顺序检查，首个失败即抛 `SpiFramingError`（附 `kind` 与计数器名）或 `SpiSequenceError`：

1. 字节串/槽长必须 512（`kind="short"` → `short_xfers`）
2. magic == `"SP"`（`kind="magic"` → `bad_frames`）
3. version == 1（`kind="version"`）
4. type ∈ {1,2,3} 且等于期望类型（`kind="type"`）
5. flags 仅 bit0，且 `MORE` 只允许在 `RESPONSE`（`kind="flags"`）
6. reserved == 0（`kind="reserved"`）
7. `payload_len ≤ 500`（`kind="length"`）
8. CRC 匹配（`kind="crc"` → `crc_errors`）
9. 若调用方给出期望 seq：`seq == expected_sequence`（`SpiSequenceError` → `sequence_errors`）

分类按“首个失败检查”计，因此被破坏到改头的帧可能计为 `bad_frames` 而非 `crc_errors`；计数不用于精确区分物理错误源，只用于观测与重试统计。之后主机再调用 `wire.parse_frame()` 校验 v2 逻辑帧（失败计 `protocol_errors`，不重试），再核对 v2 `sequence`（不符计 `sequence_errors`，可重试）。

## 5. 请求-响应同步、ACK 与重试

### 5.1 一问一答与序号

- 主机串行执行 `xfer`（内部 `threading.RLock`），始终只有 1 个未决逻辑请求；`open()` 后序号从 1 开始，每次**尝试**递增（16-bit 回绕，0 是合法回绕值）；重试换新序号；同一尝试的 `CONTINUE` 复用该尝试的 seq。
- 从机只能回复当前请求/续传；响应槽 seq 必须等于当前尝试 seq；内嵌 v2 帧 sequence 也必须等于它；否则分别计 `sequence_errors`（可重试）或 `protocol_errors`（不可重试，见下）。
- 不存在异步帧队列：收到 `GROUP_SAMPLE`、`LOG_EVENT`、`IMAGE_CHUNK` 或任何不符合当前 `expect`/ACK 语义的帧，按 `SpiProtocolError` 处理且不重试。原型不实现主动采样/推送。

### 5.2 `xfer` 的应答匹配规则

```python
payload = transport.xfer(
    command, payload=b"", *, expect=None,
    allowed=(wire.STATUS_OK,), timeout=None, retries=None,
) -> bytes
```

- `expect=None`（ACK-only，如 PING、WRITE）：只接受 `CMD_ACK`；负载必须恰为 2 字节 `<请求命令, 状态>`；回显命令必须等于请求命令；`status ∈ allowed` 才成功，返回这 2 字节；`status ∉ allowed` 抛 `SpiRejected`（计 `rejected`，不重试）。
- `expect=<命令号>`（如 READ→READ_VALUE）：接受 `expect` 命令且序号匹配的应答并返回其 payload；`CMD_ACK` 回显错误/长度错/`status ∉ allowed` → `SpiRejected`（非 OK 状态）或 `SpiProtocolError`；`status ∈ allowed` 的 ACK 在 expect 非 None 时也属 `SpiProtocolError`（与串口语义一致：不把 ACK 当期望数据帧）。其它命令 → `SpiProtocolError`。
- `allowed` 可显式放宽（如允许 `STATUS_VALUE_CHANGED`）；空集合/非法状态码/`expect == CMD_ACK` 在主机侧直接拒绝。默认只接受 `STATUS_OK (0)`。
- 返回的是应答 payload：ACK-only 时是 `<请求命令, 状态>`；`expect` 时是该命令 payload。

### 5.3 超时

主机对**每一次后端 `xfer`（每个 CS 相位）**施加 `timeout_s` 硬时限（`Thread.join(timeout_s)`）；不是整个请求的总时限。`SpiConfig.timeout_s` 默认 low=0.2s、medium=0.1s。一次 split 槽交换最坏等待 `2×timeout_s + turnaround_gap_s`；若重试，按尝试次数累加。

两类超时分开处理：

| 情形 | 判定 | 处置 | 计数 |
| --- | --- | --- | --- |
| 后端主动抛 `TimeoutError`（线程已结束，总线无悬挂调用） | `future/thread` 已结束且异常为 `TimeoutError` | 记为可重试，消耗重试次数；重试发新 seq 的 `REQUEST` | `timeouts += 1`；重试时 `retries += 1` |
| 后端调用超过 `timeout_s` 仍阻塞（线程仍存活） | `join` 到期且线程 alive | 置 `faulted=True`，记录 `fault_reason`，**不重试**；此后 `ready()` 为 False，`xfer` 抛 `SpiNotReadyError`，必须 `close()` + `open()` | `timeouts += 1`、`faults += 1`、本次请求 `failed += 1` |

`close()` 不能杀死仍阻塞在旧 `xfer` 中的工作线程（daemon 线程）；原型把该线程遗弃，之后 `close()/open()` 重建状态。**硬件风险**：旧线程若在重新打开后返回，可能影响共享后端/从机状态；生产实现应使用可取消的内核/驱动层超时或有界工作线程 + 隔离重建，本原型只在测试 fake 上验证了软超时与重开。不要依赖“硬超时后立即重开一定安全”，见第 10 节。

### 5.4 重试规则

每次尝试 = 新 seq 的 `REQUEST` 槽交换（+ 必要续传）；重试次数 `retries`（配置默认 2，`xfer(..., retries=N)` 可按调用覆盖，0..10）→ 最多 `1 + retries` 次尝试。**每次重试都从新 `REQUEST` 开始**，不复用旧分片，不拼接旧 RX。

| 失败类别 | 异常 | 可重试 | 计数器 | 备注 |
| --- | --- | --- | --- | --- |
| 后端主动超时 | `SpiTimeoutError(retryable=True)` | 是 | `timeouts` | 线程已结束 |
| 槽短读/短写相 RX | `SpiFramingError(kind="short")` | 是 | `short_xfers` | 返回长度不等于 512（split 相位）或 1024（single） |
| CRC 不匹配 | `SpiFramingError(kind="crc")` | 是 | `crc_errors` | 含负载/头/CRC 任何位翻转 |
| 魔数/版本/类型/flags/reserved/长度错 | `SpiFramingError(kind=...)` | 是 | `bad_frames` | 含分片超限 `kind="fragments"` |
| 槽 seq 或 v2 seq 不匹配 | `SpiSequenceError` | 是 | `sequence_errors` | 按失步重试新 seq |
| 后端 I/O 错（`OSError`） | `SpiIoError` | 是 | `io_errors` | 如 `xfer2` 报 EIO；不自动重新 open |
| 设备 ACK 非允许状态 | `SpiRejected` | **否** | `rejected` | 设备明确拒绝，重试无意义 |
| 应答命令/ACK 形状/长度/v2 帧非法/不支持的推送 | `SpiProtocolError` | **否** | `protocol_errors` | 从机语义错误，重试不解决 |
| `read_value` 返回长度不符 | `SpiProtocolError`（`validate` 内） | **否** | `protocol_errors` | 同上 |
| 主机硬超时 | `SpiTimeoutError(retryable=False)` | **否** | `timeouts` + `faults` | 进 faulted，需重开 |
| 后端不可用/打开失败 | `SpiBackendError` | **否** | —（open 失败不计） | 打开前/后端实现异常；`spidev` 缺失有明确提示 |
| 写后读回不一致 | `SpiVerifyError` | **否** | `verify_errors` | 两次传输请求本身都成功，见 5.5 |

重试耗尽：抛最后一次尝试的异常（可能是 `SpiFramingError`/`SpiSequenceError`/`SpiTimeoutError`/`SpiIoError`），`failed += 1`，`last_error` 记录，`ready()` 仍为 True（除非硬超时）。

### 5.5 读值与写参数（复用 agent-v2 布局）

- `read_value(address, width) -> bytes`：主机侧校验 `address ∈ 1..0xFFFFFFFF`、`width ∈ {1,2,4}`；发 `READ(13)`，payload `<IB>` = address + width；`expect=READ_VALUE(14)`；校验返回长度恰为 `width`，否则 `SpiProtocolError`（不重试）。读值为降级档保留能力。
- `write_value(address, data) -> bytes`：
  1. 校验 `len(data) ∈ {1,2,4}`、地址非 0；发 `WRITE(4)`，payload `<IB>` + data（`<IB>` 中 `I` 为 address，`B` 为 width=len(data)）；
  2. **必须**收到 `ACK(5)` 且回显命令为 `WRITE` 且状态为 `STATUS_OK(0)`；否则 `SpiRejected`/`SpiProtocolError`，**不继续读回**，也不重试；
  3. ACK 成功后立刻发 `READ(13)` 读回同地址同宽度；读回字节必须等于写入数据，否则抛 `SpiVerifyError` 并计 `verify_errors`（不重试）；
  4. 返回读回字节（与写入相同）。没有变量元数据，故返回原始字节，不尝试解码为标量值。
- `PERSIST(22)` 未实现；SPI 降级档关闭参数保存到 Flash 的路径。注意：由于无“重复请求去重/ack_seq”，若从机执行了 WRITE 但响应丢失，主机重试可能重复写（标量写幂等，风险主要是副作用类命令）；本原型只暴露 WRITE，且要求 ACK+读回。

### 5.6 错误计数（`COUNTER_NAMES`，共 18 项）与状态快照

`state() -> SpiState` 返回只读快照：`opened`、`ready`、`faulted`、`fault_reason`、`backend_ready`、`config`、`last_error`、`counters`（副本）。`ready()` = `opened and not faulted and backend.ready()`；`open()` 重置计数、序号、故障标志；`close()` 保留计数到下次 `open()` 以便诊断。

| 计数器 | 含义 |
| --- | --- |
| `requests` | 开始的逻辑 `xfer` 请求数（含 `read_value`/`write_value` 内部的每次 xfer；参数校验失败不计） |
| `attempts` | 逻辑尝试次数（每次重试 +1） |
| `transactions` | 槽交换次数（请求槽→响应槽；每个续传分片也算一次） |
| `xfers` | 后端 `xfer` / CS 相位调用次数：split 每次槽交换 2，single 为 1；含失败相位 |
| `retries` | 重试尝试数（attempt 序号 > 0 的次数） |
| `continuations` | `CONTINUE` 续传槽交换次数（不含首片） |
| `ok` / `failed` | 逻辑 `xfer` 成功/最终失败次数（`validate` 失败算 failed；`write_value` 的读回不一致不计 failed，另计 `verify_errors`） |
| `timeouts` | 超时次数（每次尝试中的每次后端超时或硬超时 +1） |
| `crc_errors` | 槽 CRC 不匹配次数 |
| `bad_frames` | 魔数/版本/类型/flags/reserved/长度/分片超限等成帧语义错误次数 |
| `short_xfers` | 后端返回长度不符（短读）次数 |
| `sequence_errors` | 槽 seq 或 v2 帧 seq 不匹配次数 |
| `io_errors` | 后端 `OSError` → `SpiIoError` 次数 |
| `rejected` | 设备 ACK 非允许状态被拒次数 |
| `protocol_errors` | 协议语义错误（ACK 形状/应答命令/非法 v2 帧/读长度不符）次数 |
| `verify_errors` | `write_value` 读回不一致次数 |
| `faults` | 主机硬超时导致 faulted 的次数 |

一次示例（split，一次 READ 首轮 CRC 错、重试成功）：`requests=1, attempts=2, retries=1, transactions=2, xfers=4, crc_errors=1, ok=1`。一次 3 片响应（split）：`requests=1, attempts=1, transactions=3, continuations=2, xfers=6, ok=1`。`sleep` 注入只用于 gap，硬超时始终用真实 `Thread.join` 时钟。

## 6. 与 `protocol/agent-v2.txt` 的复用边界

**原则**：SPI 只是新的传输封装；v2 命令语义与负载布局尽量原样复用，传输完整性/成帧/时序由 SPI 槽层负责。`protocol/agent-v2.txt` 本身**未被修改**，串口路径也不受影响。

### 6.1 直接复用

| 复用项 | 来源 | 用法 |
| --- | --- | --- |
| 协议版本/帧常量 | `agent_protocol.PROTOCOL_VERSION=2`、`HEADER_SIZE=6`、`V2_PAYLOAD=480`、`MAX_FRAME=486` | 内嵌 v2 逻辑帧的版本/长度/上限 |
| `Frame` 与 `parse_frame()` | `agent_protocol.py` | 响应重组后校验 `<BBHH>` 头、版本、长度；请求构造后测试也用同一 `parse_frame()` 对照 |
| `build_frame()` / COBS 编码 | `agent_protocol.py` | 主机请求先走 `build_frame()` 校验 command/sequence/payload 合法性，再经 `cobs_decode()` 取回原始逻辑帧（COBS 本身不发送） |
| 命令号 | 15 PING、13 READ、14 READ_VALUE、4 WRITE、5 ACK、0 HELLO、8 CAPS、29 CAPS_EXT 等 | 仅实现 PING/READ/WRITE；其余保留号值不改 |
| 负载布局 | READ `<IB>`；ACK `<BB>`（回显命令+状态）；WRITE `<IB>`+标量数据 | `read_value`/`write_value` 按此编码/解析 |
| ACK 状态码 | `STATUS_OK=0`、`STATUS_NAMES`、各错误状态（1..14） | `SpiRejected` 携带 `command/status/status_name`；`allowed` 过滤；默认仅 OK |
| 读值/写参数语义 | agent-v2 READ→READ_VALUE、WRITE→ACK、（写后读回由上层语义承担） | `read_value`/`write_value` 复用，不新增命令号 |

### 6.2 被 SPI 槽层替代

| agent-v2（COBS 字节流） | SPI 原型 |
| --- | --- |
| COBS 编码 + 0x00 定界 + 流式 `CobsDecoder` 重同步 | 固定 512B 槽 + magic/version/type/flags/seq/length + CRC16；“重同步”= 以 CS 边界和每轮新 REQUEST 为单位丢弃整轮，不做字节流拼接 |
| USB 无 CRC；UART 需另行验证完整性 | SPI 槽自带 CRC-16/CCITT-FALSE（协议级附加，属 SPI 传输层，不改写 agent-v2 文本） |
| 字节流异步推送（GROUP_SAMPLE/LOG_EVENT/IMAGE_CHUNK 可在任意时刻到达） | 严格“一个主机请求 → 一个 v2 应答帧”；异步推送不支持，收到即 `SpiProtocolError` |
| 串口 `command()` 的 pending 表 + 异步 `_reply` | 同步 `xfer`：每次尝试新建槽序号，响应在同一事务/下一 CS 相位取回；不存在后台 read 线程与 pending map |
| `HELLO → ACK 然后 CAPS`（一串两帧） | **未适配**：一个响应槽/一次组装只含一个 v2 帧，放不下两帧；SPI 会话引导方式待定（见 6.3） |
| 2s PING、6s 会话超时、组采样/图像/LOG 调度 | 未实现自动 keepalive/会话；`ping()` 为手动探针；组采样/图像/LOG 未接入 |

### 6.3 明确未适配、留给后续的部分

- **HELLO/CAPS 引导**：agent-v2 要求 HELLO 后先 ACK 再 CAPS 两帧；本原型单响应槽容纳一个 v2 帧，尚未定义 SPI 专用引导（候选：SPI 上 CAPS 作为 HELLO 的单一应答、或新增可查询 CAPS 的请求；需与 MCU 从机规格对齐后确定）。当前 `xfer(CMD_HELLO)` 不具备原串口语义，**不要**直接用于握手。
- **GROUP_SAMPLE 主动采样与“短录”**：agent-v2 的 GROUP_SET 之后由固件主动推 GROUP_SAMPLE；SPI 从机不能主动发。要保留短录，需要定义主机轮询命令/取样本事务（agent-v2 中没有对应请求），不在本原型范围。降级档常量标记 `short_recording=True` 是**策略预算**，不代表采样调度已实现。
- **图像（IMAGE_CTRL/IMAGE_CHUNK）、LOG（LOG_SET/LOG_EVENT/LOG_STATS）、PERSIST、VOFA**：原型不实现，降级档全部关闭；`vofa.py` 未接入。
- **能力协商**：没有 `LINK_CAPS(30)`/`LINK_SET(31)`、没有 budget 字段；`SpiProfile` 是主机侧静态常量，不是与 MCU 协商出来的结果。

## 7. 能力降级常量

`spi_transport.py` 中 `SpiProfile` 冻结实例（不是协商结果，也未接入 Workbench；传输层不会强制这些上限，需上层调度遵守）：

| 字段 | `SPI_PROFILE_LOW`（低档） | `SPI_PROFILE_MEDIUM`（中档） |
| --- | --- | --- |
| `name` | `"low"` | `"medium"` |
| `speed_hz` | `1_000_000`（1 MHz） | `4_000_000`（4 MHz） |
| `timeout_s`（每次后端 xfer） | `0.2` | `0.1` |
| `retries` | `2` | `2` |
| `max_slots`（采样槽） | `8` | `16` |
| `max_groups`（周期组） | `2` | `4` |
| `min_period_ms`（最短周期） | `100` | `50` |
| `short_record_seconds`（短录时长） | `30` | `60` |
| `read_values` | ✅ True | ✅ True |
| `short_recording` | ✅ True | ✅ True |
| `write_requires_ack` | ✅ True | ✅ True |
| `image` | ❌ False | ❌ False |
| `high_rate_vofa` | ❌ False | ❌ False |
| `long_recording` | ❌ False | ❌ False |
| `log_stream` | ❌ False | ❌ False |
| `log_flood` | ❌ False | ❌ False |

- `SPI_PROFILES = {"low": LOW, "medium": MEDIUM}`；`profile.allows(name)` 只接受 `SPI_CAPABILITY_NAMES` 中的字段名，未知名字抛 `ValueError`。
- `SPI_DISABLED_FEATURES = ("image", "high_rate_vofa", "long_recording", "log_stream", "log_flood")`，两档都关闭；测试逐项核对 `allows()` 与属性。
- 两档只在速率/容量/短录时长上放宽：中档 4 MHz、16 槽、4 组、50ms、60s；低档 1 MHz、8 槽、2 组、100ms、30s。**不放开任何被降级能力**。
- 写参数在两档都要求 ACK（`write_value` 硬编码：ACK status=0 + READ 读回比对，见 5.5），不存在“无 ACK 即成功”的路径。
- 这些数值是**原型初值**：没有在真机上测过吞吐、时延、丢帧率或从机处理能力；`config_for_profile(profile, bus=0, device=0, mode=0)` 只把 `speed_hz/timeout_s/retries` 注入 `SpiConfig`，其余上限由上层调度/记录逻辑自行遵守。
- 粗略时延估算（仅作预算参考，未实测）：每 512B 槽在 1 MHz 约 4.1 ms、4 MHz 约 1.0 ms；split 下一次单槽应答（请求 512B + gap 1ms + 响应 512B）低档约 9–10 ms、中档约 3–4 ms，另加重试、主机/内核调度与多片。低档 100ms、中档 50ms 的最短周期是否可达、短录容量是否够，必须真机测量后再定；图像、高率 VOFA、长录、LOG 洪泛在这些预算下明确关闭（不在 SPI 回退中承诺带宽）。

## 8. Linux `spidev` 配置与 API

### 8.1 配置 `SpiConfig`

```python
SpiConfig(
    bus=0, device=0,              # /dev/spidev<bus>.<device>；device 即片选号
    speed_hz=1_000_000, mode=0,   # 8-bit MSB-first；mode 0 默认
    bits_per_word=8,
    timeout_s=0.2,                # 每次后端 xfer 的主机硬时限（秒）
    retries=2,                    # 0..10；最多 1+retries 次尝试
    turnaround_mode="split",      # "split"（默认）或 "single"
    turnaround_gap_s=0.001,       # split 两条 CS 之间等待（秒），0..1；turnaround_gap 为别名
)
```

- 属性/校验：`device_path` → `/dev/spidev{bus}.{device}`；`chip_select` → `device`；`turnaround_gap` → `turnaround_gap_s`。`bus/device` 0..255、`speed_hz` 正整数、`mode` 0..3、`bits_per_word == 8`、`timeout_s` 有限正数、`retries` 0..10、`turnaround_mode ∈ {"split","single"}`、`turnaround_gap_s` 有限且 0..1；非法值 `ValueError`。
- 默认 `SpiConfig()` 等价于低档的 speed/timeout/retries + 默认 split/1ms；**默认 bus=0/device=0 不是对板端节点的推荐**，启用 overlay 后务必按实际枚举的 `/dev/spidev*` 设置，并避开 spi-nor 的 `spi0.0`。

### 8.2 后端 `SpiBackend` / `SpidevBackend`

```python
class SpiBackend(ABC):
    def open(self, config: SpiConfig) -> None: ...
    def close(self) -> None: ...
    def xfer(self, tx: bytes) -> bytes: ...   # 一次 CS 有效区间；返回同长 RX
    def ready(self) -> bool: ...              # 默认 True；可反映从机 ready GPIO
```

- `SpidevBackend`：`spidev` 在 `open()` 内**延迟导入**，模块导入不要求安装 spidev；`open` 调 `spidev.SpiDev().open(bus, device)` 并设置 `max_speed_hz`、`mode`、`bits_per_word`、`lsbfirst=False`；`xfer` 调 `xfer2(list(tx))`，只接受 512B（split 相位）或 1024B（single 事务）；失败包装为 `SpiBackendError`/`SpiIoError`。`close` 幂等；重复 `open` 拒绝。`spidev` 缺失时抛出带安装提示的 `SpiBackendError`。
- 注入 fake：`SpiTransport(config, backend=MyBackend(...))`；测试里的 `FakeBackend` 每次 `xfer` 就是一条 CS 相位，记录原始 TX；`FakeSpiSlave` 按线格式解析主机槽并生成响应槽（含分片、故障注入）。
- `SpiTransport(config=None, backend=None, *, sleep=time.sleep)`：`sleep` 仅用于 split 的 gap 等待（测试注入记录函数）；硬超时用真实 `Thread.join` 时钟，不经过 `sleep`。

### 8.3 `SpiTransport` 公开接口

| 方法 | 说明 |
| --- | --- |
| `open() -> SpiTransport` | 打开后端并开始新会话：清空计数、seq、故障；可作上下文管理器（`with SpiTransport(...) as t:`） |
| `close() -> None` | 幂等关闭后端；保留计数/故障供诊断；不杀死旧阻塞工作线程（见 5.3） |
| `ready() -> bool` | 已打开、未 faulted、且 `backend.ready()` 为真 |
| `state() -> SpiState` | 快照：opened/ready/faulted/fault_reason/backend_ready/config/last_error/counters（副本） |
| `xfer(command, payload=b"", *, expect=None, allowed=(STATUS_OK,), timeout=None, retries=None) -> bytes` | 一次逻辑请求；规则见第 5 节 |
| `ping() -> bool` | `xfer(CMD_PING)`，要求 ACK OK；成功 True，失败抛异常；不自动周期发送 |
| `read_value(address, width) -> bytes` | READ→READ_VALUE；width 1/2/4；长度校验 |
| `write_value(address, data) -> bytes` | WRITE→ACK(OK)→READ 读回；返回读回字节；不一致抛 `SpiVerifyError` |
| `encode_slot/decode_slot/crc16_ccitt_false` | 槽/CRC 辅助函数，可用于工具或 fake 从机；`decode_slot` 规则见 4.5 |

异常继承：`SpiError` 为基类；`SpiNotReadyError`、`SpiBackendError`、`SpiTimeoutError`、`SpiIoError`、`SpiFramingError`、`SpiSequenceError`、`SpiProtocolError(SpiError, ValueError)`、`SpiRejected(SpiError, ValueError)`、`SpiVerifyError(SpiProtocolError)`。可重试性/计数器见 5.4。

### 8.4 使用示例（仅示意；当前板端 `/dev/spidev*` 不存在，未运行）

```python
from smartcar_debug.spi_transport import (
    SPI_PROFILE_LOW, SpiConfig, SpiTransport, config_for_profile,
)

cfg = config_for_profile(SPI_PROFILE_LOW, bus=0, device=0)  # 修改为实际枚举的 spidev 节点
transport = SpiTransport(cfg)  # 默认 SpidevBackend；需 Linux + spidev + 已启用 overlay
transport.open()
try:
    transport.ping()                              # PING -> ACK(OK)
    raw = transport.read_value(0x20001234, 4)     # READ -> READ_VALUE
    transport.write_value(0x20001234, b"\x01\x00\x00\x00")  # WRITE -> ACK(OK) -> READ 读回
finally:
    transport.close()
```

启用 overlay + 重启并确认节点/权限后，才可在板上验证；当前不得据示例直接访问 `spi0.0`（启动 NOR）。

## 9. 测试

### 9.1 运行方式与结果

```powershell
# 仓库根目录；本次使用自带 Python 3.12.14（系统无 python/pytest/spidev/serial）
python -m unittest tests.test_spi_transport -v
# 或
python tests/test_spi_transport.py -v
```

本次结果：**`Ran 42 tests ... OK`**（`tests.test_spi_transport` 模块方式与直接脚本方式均通过；42 个测试方法 + 103 个 `subTest` 场景；约 0.3s，连续 4 次运行通过）。`pytest` 未安装，全部基于标准库 `unittest`，无新增依赖。测试只使用 fake 后端 / fake 从机 / 注入的 fake `spidev` 模块，不导入真实 `spidev`、不打开 `/dev/spidev*`、不连接真车。

### 9.2 覆盖内容（42 个测试方法 / 103 个 `subTest` 场景）

| 测试类 | 覆盖点 |
| --- | --- |
| `CrcAndSlotTests` | CRC 标准向量 `0x29B1` 与独立逐位参考对比；槽字段偏移/LE/零填充/CRC 覆盖范围；`encode_slot`↔`decode_slot` 往返与 padding 忽略；short/magic/version/type/flags/reserved/length/CRC 错误及 seq 不匹配；参数边界 |
| `ConfigAndProfileTests` | 默认 bus/device/speed/mode/CS/timeout/retries/`turnaround_mode`/`turnaround_gap_s`；非法配置拒绝；低/中档差异与公共降级项（关图像/高率 VOFA/长录/LOG 流/LOG 洪泛，保留读值/短录/写需 ACK）；`config_for_profile` |
| `SpidevBackendTests` | spidev 缺失的明确报错；用 fake spidev 模块验证 `open(bus,device)`、`max_speed_hz/mode/bits_per_word/lsbfirst` 设置、512B/1024B `xfer2`、重复打开/关闭/幂等；打开失败关闭句柄并包装错误；`SpiTransport` + `SpidevBackend` + fake spidev 的 split/single 端到端联调 |
| `LifecycleTests` | 打开前/关闭后 `ready/state/xfer`；`open/close` 幂等与重开清计数/seq/故障；`state().counters` 是副本；`backend.ready()==False` 阻止事务且不触碰总线；构造参数类型检查 |
| `CommandTests` | split/single 下 PING 的 TX 布局、两条 CS/gap、固定 512 槽、CRC、去 COBS 的 v2 帧与 `wire.parse_frame` 复用；READ→READ_VALUE 往返与 seq 递增；READ 长度错误与参数校验；WRITE→ACK→读回完整链路；ACK 非 OK 拒绝且不读回/不重试；读回不一致 `SpiVerifyError`；WRITE 必须 ACK（非 ACK 应答/回显错/长度错均协议错误）；READ 的 ACK 拒绝；`allowed` 放宽非 OK 状态；主机参数错误不产生事务 |
| `RetryTimeoutTests` | 首轮 CRC 错重试成功（新 seq）；CRC 持续错耗尽重试且传输仍可用；后端 `TimeoutError` 重试成功/耗尽；`xfer(retries=N)` 每次覆盖；主机硬超时 → `faulted`、不重试、不再触碰后端、close/open 后恢复；短响应按新 REQUEST 重试、不流式拼接；请求相位短读；槽 seq 错与内嵌 v2 seq 错重试；错误应答命令/未请求的 GROUP_SAMPLE/LOG_EVENT 不重试；magic/version/type/flags/reserved/length/crc 各类坏槽重试后成功 |
| `FragmentationTests` | 300B 应答拆 3 片，split/single 下 `MORE`+`CONTINUE` 重组、每片独立 CS/gap、续传同 seq；分片 CRC 错整轮重发（不复用旧片）；超过 4 个响应槽被拒；续传响应槽 seq 错整轮重试 |

Fake 从机独立实现了位运算 CRC 与槽解析/编码（不复用生产 `encode_slot/decode_slot`），直接核对主机请求槽的 magic/版本/类型/seq/len/CRC/零填充，并用独立构造的 v2 帧驱动 `parse_frame` 路径；spidev 层仅用 fake 模块验证调用序列与配置参数。

### 9.3 未覆盖（必须如实说明）

- **真实硬件**：无 `/dev/spidev*`、无真实 `spidev.xfer2`/内核驱动/GPIO 片选/时钟/电平/接线/信号完整性/EMC 测试；真实总线速率、建立保持时间、MISO 三态、上电时序、1ms gap 是否足够、single 是否可行均未测。
- **MCU 从机**：无 RT1064 固件（LPSPI slave、DMA/中断、两条 CS 之间解析与响应准备、分片、异常处理、超时复位）实现与联调；本仓库的 fake 从机不是可烧录从机。
- **板端集成**：overlay 启用/重启、`/dev/spidev` 节点与 bus/device 编号核对、权限/udev、与 spi-nor 的互斥、真实部署均未做；未改 `/boot`。
- **协议适配**：HELLO/CAPS 引导、组采样轮询/短录调度、LOG、图像、PERSIST、VOFA、能力协商、`LINK_CAPS`/`LINK_SET`、预算字段、Workbench 接线均未实现。
- **并发/长稳**：未测多线程并发调用（内部串行化，未做压力测试）、长时间运行、重复插拔/重开、内核错误注入、硬超时后旧工作线程真实回绕风险；`spidev` 路径只在 fake 模块上验证，未测真实内核 `xfer2` 阻塞/中断/信号行为。
- **性能**：未测吞吐/时延/jitter/CPU 占用；低/中档预算与 `turnaround_gap_s=1ms` 均为待实测初值；图像/高率 VOFA/长录/LOG 洪泛带宽明确不在本次承诺范围。

## 10. 未实现 / 硬件待验证清单

### 10.1 未实现（本原型范围外）

- MCU 从机固件与 LPSPI/DMA/中断驱动（含 split 下“收请求 CS → gap 内准备响应 → 下一 CS 输出”的状态机、CS 复位、分片队列、CRC 校验、超时/错误响应）。
- agent-v2 SPI 会话引导（HELLO→ACK+CAPS 双帧如何映射到单帧响应槽）；PING 心跳/会话过期的自动调度；重连/会话恢复。
- GROUP_SET/GROUP_SAMPLE 的 SPI 轮询化（短录数据通路）；图像；LOG；PERSIST；VOFA；Workbench/前端接入；MCP 工具接线。
- 能力协商（`LINK_CAPS(30)`/`LINK_SET(31)`、budget 字段）、窗口/重复块去重（`ack_seq`/window）、多帧同块、请求分片、DMA 描述符协议。
- 硬超时后对旧工作线程的安全取消/隔离重建（当前只能遗弃线程并 close/open；有残留风险）。
- 板端 overlay 启用、重启、udev/权限与部署脚本（本任务只允许新增自己的三个文件，未改 `/boot`）。

### 10.2 硬件/板端待验证

| 项目 | 现状 / 待办 |
| --- | --- |
| overlay 与节点 | `sun60i-a733-spi3-cs0-cs1-spidev.dtbo` 已安装未启用；需启用 + 重启，确认 `/dev/spidev*` 实际节点（bus/device 编号、cs0/cs1 对应）与权限；确认不占用 `spi0.0` 启动 NOR；当前 `/dev/spidev*` 不存在 |
| 电气/接线 | SCK/MOSI/MISO/CS 与 RT1064 引脚、电平、共地、上拉、线长；CS 低有效假设；MISO 空闲电平（上拉/下拉）与错误检测；RT1064 侧 LPSPI 从机选脚与 pinmux |
| SPI 参数 | mode 0、8-bit、MSB-first 在真实从机的验证；1 MHz / 4 MHz（及更高）信号质量与从机最高时钟；bits_per_word/lsbfirst 设置与内核一致性 |
| split 时序 | 两条 CS 之间 `turnaround_gap_s`（默认 1ms）是否覆盖 RT1064 收请求→校验→准备响应→TX FIFO/DMA 的时延；连续事务/续传下的最小可行 gap 与 jitter；从机是否能在超时内就绪；必要时调 gap 或退回 single（需硬件实时能力证明） |
| single 时序 | 同 CS 1024B 内从机实时应答的可行性（默认不假设可行）；若不可行需在从机规格/文档明确禁用 |
| 吞吐/时延 | 用真实 `/dev/spidev` 测每次槽交换墙钟耗时、P95/P99、读值轮询、短录、丢帧；核对低/中档预算（1MHz/4MHz、8/16 槽、100/50ms、30/60s）；高率 VOFA/图像/长录/LOG 洪泛不在回退承诺内 |
| 内核/驱动 | 目标板 `spidev` 的 `xfer2` 阻塞/返回长度/错误码/CS 保持、并发调用、close 行为；`spidev` 权限（`/dev/spidev*` 属组）；无 `/dev/spidev` 时 `SpiBackendError` 可读性；dmesg 中 SPI 错误 |
| 故障与恢复 | 从机拔线/复位/供电异常时 MISO 内容与帧错误分类；主机硬超时后旧线程/句柄/CS 状态；close/open 重开是否可靠；重试导致的重复 WRITE/副作用；长时间运行与反复重连 |
| 协议引导 | 与 MCU 从机规格对齐：槽格式/CRC/split 时序是否一致；HELLO/CAPS、读值/写参数/短录轮询、分片上限、错误响应如何实现；能力预算是否由从机/固件确认 |

## 11. 交付物与验证记录

- 新增（仅这三个文件）：
  - `gateway/smartcar_debug/spi_transport.py`：主机侧原型（1070 行）。
  - `tests/test_spi_transport.py`：离线回归（42 个测试方法 / 103 个 `subTest` 场景，1352 行）。
  - `docs/SPI传输原型.md`：本文件。
- 未修改现有源码/测试/前端/`E18/`，未 Git commit，未接真车，未访问真实 SPI 节点，未改 `/boot`。`protocol/agent-v2.txt` 保持原样；串口路径与现有测试未受影响（本任务未动它们）。
- 验证命令与结果：
  - `python -m unittest tests.test_spi_transport -v` → `Ran 42 tests ... OK`，退出码 0；共 42 个测试方法 + 103 个 `subTest` 场景（自定义结果计数器统计，0 失败），约 0.3s，连续 4 次通过（Python 3.12.14，bundled runtime；该环境无 `spidev`/`pytest`/`serial`）。
  - `python tests/test_spi_transport.py -v` → `Ran 42 tests ... OK`，退出码 0。
  - `python -m py_compile gateway/smartcar_debug/spi_transport.py tests/test_spi_transport.py` → 通过。
- 环境说明：本机无 `spidev`，`SpidevBackend` 的真实导入路径只验证了“缺失时报可读错误”；其配置/调用通过注入 fake `spidev` 模块测试；真实 Linux spidev 行为待 overlay 启用 + 重启后在板上验证。
- 并行产物约定（由其他子任务维护，若文件名/内容有差异以各自落盘为准）：`docs/porting/spi-mcu-port.md`（MCU 从机规格）、`docs/传输回退与能力降级设计.md`（传输回退与能力降级设计）。本文件描述的是主机原型**实际落盘行为**；两者若有出入，需在联调前对齐，尤其是槽头、CRC 覆盖范围、默认 split 时序与响应相位语义。
