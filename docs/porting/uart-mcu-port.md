> **历史原型**  本文记录早期 UART 方案。1.3.0 的 UART 实现在 COBS 编码前追加 CRC16，两种线格式不兼容。接入新硬件请按 [MCU 链路指南](mcu-links.md) 操作。

# UART 回退：MCU 侧端口实现规格

> 状态：**设计规格；未实现、未在 E18/真机验证**。本文件只新增本文件；不改源码、测试、E18 固件，不构建、不烧录、不提交 Git。
>
> 线格式的唯一基准是 lead 在 2026-12-16 的仲裁与主机原型 [uart_transport.py](../../gateway/smartcar_debug/uart_transport.py)：**SLIP + 8 B 链路头 + CRC-16/CCITT-FALSE**，link payload 原样承载现有 COBS v2 帧（含尾 `0x00`）；`max_payload` 默认 **512**（可配置）；无链路 ACK/重传/去重，无 `LINK_CAPS`/`LINK_SET`。
>
> 当前 E18 正式数据通道仍只有 USB CDC；[porting/README.md](README.md)、[protocol/agent-v2.txt](../../protocol/agent-v2.txt) 中“UART CRC/端口未完成”的表述与本设计不冲突——本文不把它们改成“已实现”。主机原型未接 Workbench/设备服务，MCU 侧端口尚未存在；所有带宽、周期、变量数均为**估算/规划值，必须实测**。

## 0. 结论速览

| 项 | 本规格口径 | 状态/依据 |
| --- | --- | --- |
| 物理层 | UART TTL，8N1，无硬件流控；默认 115200；试验档 921600 / 1500000 / 3000000 | 设计；E18 未验证 |
| 线格式 | 每帧 SLIP 编码：`END=0xC0`，转义 `0xDB 0xDC`/`0xDB 0xDD`；仅尾部一个 END | 主机原型已实现 |
| 未转义帧 | `A5 5A`(2) + `ver=01`(1) + `frame_type`(1) + `seq u16 LE`(2) + `len u16 LE`(2) + payload + `CRC16 LE`(2) | 主机原型已实现 |
| CRC | CRC-16/CCITT-FALSE：poly `0x1021`，init `0xFFFF`，refin/refout=false，xorout=0；`"123456789"`→`0x29B1`；覆盖 `magic..payload` | 主机原型已实现；MCU 需同参数 |
| payload | **一个完整 v2 COBS 帧，含末尾 `0x00`，原样不改**（不是 v2 raw，也不是多帧/分片） | lead 仲裁 |
| 链路层头/尾 | 8 B 头 + 2 B CRC；最大 link payload **512**；raw 最大 **522 B**；SLIP 最坏 **1045 B** | lead 仲裁；主机原型 `DEFAULT_MAX_PAYLOAD=512` |
| `frame_type` | 本轮固定 `0` 表示“一个 v2 COBS 帧”；主机集成调用 `write(payload)` 不传非 0；MCU 收到非 0 整帧丢弃、计 `bad_type` | 本规格约定；见 §6 |
| 序号 | 链路层独立 u16（0..65535 回绕），与 v2 业务头 seq 无关；只做观测，**不做去重/匹配** | 主机原型已实现 |
| ACK/重传 | 链路层无 ACK、无重传、无分片重组。端到端 ACK、超时、重试策略由 v2 上层负责 | 主机原型已实现 |
| 最大 v2 帧 | 所有现有合法 v2 帧（含 480 B IMAGE_CHUNK → 489 B COBS、36 条 LOG_SET → 484/485 B COBS）均能装入 512 B link payload | 实测/复算，见 §2.6 |
| 能力 | UART 本轮 **`AGENT_ENABLE_IMAGE=0`、image 不宣称**；默认 LOG/PERSIST 关闭；保留基础 Watch/READ、短录、RAM WRITE+ACK+读回 | 主机 `uart_transport_caps()` 为建议，未接线 |
| wake | **禁止调用/依赖 `wake_cdc_port`；不操作 DTR/RTS；不做 `reset_input_buffer` 唤醒** | 主机原型已遵守；`serial_device.py::_open` 尚未分链路 |
| 证据 | 主机侧仅 fake serial 测试；MCU 侧 0 行新代码、0 次回环、0 次上板 | 未实现/未验证清单见 §5.7 |

**三个尺寸不要混用：**

1. v2 业务 payload 上限 `AGENT_V2_MAX_PAYLOAD = 480`（CAPS 报 480）；
2. v2 帧经 COBS 后含尾 `0x00` 的字节数（最大 489：IMAGE_CHUNK；其次 485：36 条 LOG_SET）；
3. UART **link payload** 上限 512（装的是第 2 项整段字节）；link raw = 8 + link payload + 2 CRC；SLIP 最坏为 `2 × raw + 1`。

---

## 1. 复用边界：保留什么，新增什么

### 1.1 通用层（保留，不复制协议）

| 文件 | 处理 | 说明 |
| --- | --- | --- |
| `E18/code/core/agent.c`、`agent.h` | **保留**，不改 v2 帧/命令/会话/采样/校验逻辑 | `Agent_Init`、`Agent_RxBytes`、`Agent_Process`、`Agent_Poll`、`Agent_SampleV2`、`Agent_LogNext` 等继续使用 |
| `E18/code/core/agent_log.c/.h` | 保留；UART 默认不编译日志或关闭订阅 | 开启时仍走 `Agent_LogPort*`、`Agent_LogNext/Sent`；受 §4.6 限速 |
| `E18/code/core/agent_image.c/.h` | UART 构建**裁剪**（`AGENT_ENABLE_IMAGE=0`） | 不发布图像、不启用 `IMAGE_CTRL/IMAGE_CHUNK`；CAPS bit4=0 |
| `E18/code/core/flash/*`、`parameter_store.c` | 保留；PERSIST 默认不启用 | Flash 与 UART 无直接关系；PERSIST 不在本轮 UART 基线内 |
| `protocol/agent-v2.txt` | v2 业务协议保持不变 | UART 封装在链路层，不改 v2 头、命令号、CAPS/CAPS_EXT 布局 |
| USB：`agent_port.c`、`app_usb.c`、`usr/src/main.c` 的 USB 接线 | **USB 路径保持不动**，作为回归对照 | UART 必须另建端口/构建，不能把 UART 塞进 USB 端口或改 USB 帧 |

**通用层绝不感知 SLIP、CRC、链路 seq 或 UART 驱动；UART 层也不解析 v2 命令。**

### 1.2 必须保留的 `agent.h` 端口函数

这些函数签名不变，由新 UART 端口实现（或复用 RT1064 的非链路辅助实现）：

| 接口 | UART 构建中的语义 |
| --- | --- |
| `int Agent_PortSubmit(agent_channel_t channel, const uint8_t *data, size_t length)` | 收到**已编码好的完整 v2 COBS 帧（含尾 0）**。检查 `length`（1..512）与通道；把原字节复制进对应有界发送队列；非阻塞；成功返回 0 仅表示“已入本地队列”，**不是已发送，更不是对端 ACK**；队列满/长度非法/通道非法返回 -1，并在合法通道上计入 `dropped[channel]`。唤醒 TX 任务。只在任务上下文调用。 |
| `bool Agent_PortMemoryAllowed(uint32_t address, uint8_t length, bool write)` | 保持现有 RT1064 两段 RAM 窗口 `[0x20000000,0x20070000)`、`[0x20200000,0x20280000)`；其他芯片按实际链接布局替换，且必须与网关白名单一致。UART 不改变此语义。 |
| `void Agent_PortRead(..., uint8_t length)` / `void Agent_PortWrite(...)` | 保持 agent.h 的 1/2/4 字节自然对齐标量读写；不解析协议、不阻塞、不碰 Flash。完全复用 RT1064 现有实现语义。 |
| `void Agent_PortLock(void)` / `Agent_PortUnlock(void)` | 保持很短的临界区（RT1064：`taskENTER_CRITICAL`/`taskEXIT_CRITICAL`）。不得等待、睡眠、调用阻塞收发；UART ISR 与共用数据需遵守优先级约束（§3.4/§3.6）。 |
| `void Agent_PortIdentity(uint8_t build[16], uint64_t *boot, uint8_t *big_endian)` | 保持：16 B 自动构建 ID、每次上电不同的 boot token、目标字节序（RT1064 小端=0）。不得用主机/链路 seq 充当 boot。 |
| `void Agent_PortStats(agent_tx_stats_t *stats)`（`AGENT_ENABLE_STATS=1`） | 填既有 11 个 u32 字段；UART 的映射见 §3.7。**不要改 STATS 线上布局。** |

**时间/内存函数不属于新增：** `Agent_LogPortTimeUs()`（LOG 开启时 DWT 单调微秒）、`Agent_PortIdentity`、`Agent_PortRead/Write/MemoryAllowed` 全部沿用；UART 只新增链路/驱动/队列相关部分。

### 1.3 新增 UART 端口 API（建议命名；本轮未落代码）

建议拆成两层，**不把 FreeRTOS 或芯片头文件带进纯编解码层**：

| 建议文件 | 归属 | 内容 |
| --- | --- | --- |
| `E18/code/port/rt1064_uart/agent_uart_wire.c/.h` | 芯片无关、可在 PC 上编译测试 | SLIP 编解码、CRC-16/CCITT-FALSE、link raw 构造/解析、错误计数；不依赖 FreeRTOS/RT1064；供主机黄金向量对拍 |
| `E18/code/port/rt1064_uart/agent_port.c/.h` | RT1064 新端口 | 实现 `Agent_Port*`；LPUART/eDMA/ISR 板级胶水；RX 环、TX 队列/完成信号量、任务；新增下面 API |
| `E18/user/src/app_uart.c/.h`（可选） | 应用接线 | 若沿用 `app_usb.c` 分层则新建；也可把应用胶水收敛到端口文件。**不修改 `app_usb.c` 来塞 UART。** |
| `E18/code/port/rt1064/agent_port.c/.h`、`app_usb.*` | **保持原样** | 仅作 USB 参考；UART 构建不编译/不调用它们 |

RT1064 UART 端口建议暴露以下**内部 API**（属于新头文件，不是 `agent.h` 通用契约；命名可在实现评审时调整，语义不可省）：

```c
typedef struct {
    uint32_t baud;                 /* 115200 默认；试验档见 §4 */
} agent_uart_config_t;

bool Agent_UART_Init(const agent_uart_config_t *config);
void Agent_UART_OnRxByteFromIsr(uint8_t byte);                /* 或块版本 */
void Agent_UART_OnRxBlockFromIsr(const uint8_t *data, size_t length);
void Agent_UART_OnTxDoneFromIsr(void);                        /* TC 置位：DMA 已读完且最后一位发完 */
void Agent_UART_Service(uint32_t now_ms);                     /* RX 环→SLIP/CRC→Agent_RxBytes；Agent_Process */
bool Agent_UART_CheckLink(void);                              /* epoch 语义；false 时应用调用 Agent_Init */
bool Agent_UART_CanReceive(void);                             /* 环有余量且未溢出；应用/轮询用 */
void Agent_UART_RxOverflow(void);                             /* 服务任务检测到溢出后调用；ISR 只置标志 */
int  Agent_UART_TrySend(const uint8_t *v2_cobs, size_t length);/* 裸机/Agent_Board_TrySend 用；0=整帧入队 */
agent_tx_stats_t Agent_UART_TxStats(void);
void Agent_UART_LinkStats(agent_uart_link_stats_t *out);      /* 可选本地调试计数，不上 v2 线 */
```

`agent_uart_link_stats_t` 至少包含：`rx_frames`、`tx_frames`、`bad_crc`、`bad_header`、`bad_length`、`bad_escape`、`too_large`、`bad_type`、`tx_errors`。这些是**本地计数**，不塞进固定 11×u32 的 v2 `STATS`；若将来要上线，另立协议扩展。

**`Agent_UART_Init` 的职责（RTOS 参考模式）：**
- 配置所选 LPUART 为 8N1、无校验、无流控、目标波特率；配置引脚/时钟/FIFO/DMA/中断；按 `AGENT_LINK_UART` 构建；
- 建立 RX 环（建议 4096 B）、control/telemetry TX 队列、TX 完成二值信号量、唤醒信号量；初始化链路 seq、解析器、统计、epoch；
- 创建 1 kHz `sample_task` 与 TX/RX 服务任务（或由应用等价创建，但必须只有一个 `Agent_SampleV2` 调用点）；`sample_task` 的 DWT/tick 计时、`missed_sample_ticks`/`max_interval_us` 统计沿用 RT1064 模式；
- 初始化顺序：`Agent_Init()` →（可选）`Agent_RestoreParameters()` → `Agent_UART_Init()` → 应用任务 → `vTaskStartScheduler()`。不要在 ISR 中调用 `Agent_Init`；不要在调度器启动前从 ISR 调 FreeRTOS `FromISR` API（见 §3.4）。

**`Agent_UART_Service(now_ms)`：** 任务/主循环调用。排空 RX 环 → SLIP 流式解码 → 校验通过后把 payload 交给 `Agent_RxBytes`；每次调用都要执行 `Agent_Process(now_ms)`；处理溢出/重同步/链路复位；**不得阻塞等待 TX 完成，也不得主动执行 Flash 擦写**。若启用 PERSIST，`Agent_RxBytes` 派发 PERSIST 会调用 Flash，属默认关闭的例外，启用前须评估 §4.8 的阻塞/溢出风险。RTOS 下由 RX 任务周期/事件驱动，建议至少每 1 ms 或每 ≤5 ms 调用一次；`now_ms` 用 `xTaskGetTickCount()`。

**调用流：**

```text
LPUART/DMA RX ISR
  → Agent_UART_OnRxByteFromIsr(): 只写 RX 环/置溢出标志（不解析、不调 Agent_*）

RX 服务任务
  → Agent_UART_Service(now_ms)
       → SLIP 解码 → 校验 magic/ver/type/len/CRC → 丢弃坏帧并计数
       → 校验通过: Agent_RxBytes(payload, len)   // payload = COBS v2 帧含尾 0
       → 通用 agent.c: COBS 解码 → 派发命令 → Agent_PortSubmit(channel, COBS帧, len)
  → 若 !Agent_UART_CheckLink(): Agent_Init();（应用按 RT1064 main.c 模式处理）

Agent_PortSubmit / 日志 TX
  → 复制进 control/telemetry 有界队列（满则丢新帧并计数）
  → 唤醒 TX 任务

TX 任务
  → 控制优先；无控制才发遥测/日志
  → 组 link raw: [A5 5A 01 00][seq LE][len LE][payload][CRC LE]
  → SLIP 编码 → 启动 UART 发送 → 等 TC/DMA 完成或超时
  → 成功: 释放缓冲、计 tx_frames、Agent_LogSent（若是日志帧）
  → 超时/错误: stats.timeouts++、epoch++、发 END 收尾、交给 CheckLink/Agent_Init 复位
```

### 1.4 裸机/无 RTOS 路径（`examples/baremetal`）

`examples/baremetal/agent_loop.c/.h` 的 `Agent_Loop_Init/Poll/RxByte`、`Agent_Board_TrySend` 可以复用，但 UART 必须加一层链路适配，**不能把原始 UART 字节直接喂 `Agent_Loop_RxByte`**：

- 原始 UART 字节先过 SLIP+CRC；**只有校验通过的完整 link 帧**才把 `payload`（COBS v2 字节）逐字节喂给 `Agent_Loop_RxByte`。当前 `Agent_Loop_RxByte` 的“环满返回 false、保留字节重试”语义保留。
- `Agent_Board_TrySend(bytes, count)` 收到的 `bytes` 是 `Agent_PortSubmit` 转来的 **COBS v2 帧**；UART 板级必须把它包成完整 link 帧（header+CRC+SLIP），只有整个编码帧都能放入非阻塞 TX 缓冲时才返回 true；否则返回 false，让 `Agent_Loop_Poll` 保留该帧重试。**不得只入队一半 link 帧。**
- 裸机若没有 RTOS 信号量，TX 完成用 TC 标志/中断标志轮询；`Agent_Loop_Poll` 同时推进 RX 解码、TX 发送和 `Agent_Poll`（超时/采样）。RX 环满时丢弃整帧并在下一个 END 后重同步；若无法保证 ACK 环余量，降低速率或改用 RTOS 路径。
- 本文件只把裸机作为参考路径；**RT1064 实现与验收以 FreeRTOS 路径为准**，裸机 UART 适配未验证。

---

## 2. UART 链路帧格式（唯一原型口径）

### 2.1 常量与最大边界

| 常量 | 值 | 说明 |
| --- | ---: | --- |
| `DEFAULT_BAUD` / 默认档 | 115200 | 8N1；其他档位见 §4 |
| `UART_MAGIC` | `A5 5A` | 固定两字节 |
| `UART_FRAME_VERSION` | `0x01` | 链路封装版本，不是 v2 的 `0x02` |
| `FRAME_HEADER_SIZE` | 8 | magic2 + ver1 + type1 + seq2 + len2 |
| `FRAME_CRC_SIZE` | 2 | CRC-16，LE |
| `DEFAULT_MAX_PAYLOAD` | **512** | **link payload** 上限；主机 `UartTransport(max_payload=512)`，MCU 相同 |
| 最大 raw 帧 | `8 + 512 + 2 = 522` | 含 CRC，不含 SLIP 转义/END |
| 最大 SLIP 线上帧 | `2 × 522 + 1 = 1045` | 最坏每个 raw 字节都需转义 + 1 个 END |
| v2 payload 上限 | 480 | `AGENT_V2_MAX_PAYLOAD`，CAPS 不变；COBS 后最大 489，仍 <512 |
| `frame_type` | `0` | 本轮唯一有效值：payload 是一个 v2 COBS 帧 |

`max_payload` 是 **link 能力字段**：主机 `UartTransport.state()["max_payload"]` 与 MCU 编译期 `AGENT_UART_LINK_MAX_PAYLOAD` 必须一致（默认 512）。本轮**没有带内协商**；不一致时发送侧超限（`UartFrameTooLarge`）或接收侧 `too_large`，**禁止截断、禁止拆分成多帧**。若未来新增协商，必须另立版本并更新 `protocol/agent-v2.txt`。

### 2.2 未转义 raw 帧布局（多字节整数全部小端）

| 偏移 | 长度 | 字段 | 值/说明 |
| ---: | ---: | --- | --- |
| 0 | 2 | magic | `A5 5A` |
| 2 | 1 | version | `01` |
| 3 | 1 | frame_type | `00`（本轮唯一有效） |
| 4 | 2 | sequence | u16 LE；链路层独立序号，0..65535 回绕 |
| 6 | 2 | payload_len | u16 LE；仅 payload 字节数，0..512；不包含 CRC/转义/END |
| 8 | N | payload | 一个完整 v2 COBS 帧（含尾 `0x00`），原样；N=payload_len |
| 8+N | 2 | crc16 | CRC-16/CCITT-FALSE，u16 LE；覆盖 `raw[0 .. 8+N)` |

- 允许空 payload（`payload_len=0`）吗？链路编码器允许；**本轮 v2 集成不使用**：`frame_type=0` 的 payload 必须是有效 COBS v2 帧，空 payload 会被 v2 忽略/拒绝。MCU 对 `payload_len=0` 的 type 0 帧可整帧忽略并计 `bad_length`，不得派发。
- 一帧只放**一个** v2 COBS 帧；**禁止**把多个 v2 帧拼进一个 payload，也禁止把一帧拆到多个 link 帧（无分片）。
- 链路 `sequence` 与 v2 业务头中的 `seq` 互相独立：例如 v2 HELLO 的 v2 seq=1、链路 seq=0 完全合法（见 §2.7 黄金向量）。

### 2.3 CRC-16/CCITT-FALSE

- poly = `0x1021`；init = `0xFFFF`；refin=false；refout=false；xorout=`0x0000`；
- 参考校验值：`crc16_ccitt_false(b"123456789") == 0x29B1`；
- 覆盖范围：**未转义的** `raw[0 .. 8+N)`（magic 到 payload 末尾）；**不覆盖** CRC 自身、SLIP 转义字节和 END；
- 线上 CRC 按 u16 LE 写（低字节先）；
- MCU 用位运算或 256 项查表均可；查表必须与主机位运算版本同参数。RT1064 有硬件 CRC 可用时也必须用同一多项式/初值/覆盖范围，并先用 `0x29B1` 向量校验。接收端先校验 CRC，再派发 payload；坏 CRC 整帧丢弃。

### 2.4 SLIP 规则

| 字节 | 规则 |
| --- | --- |
| `END = 0xC0` | 每帧**仅尾部一个**；不接受空帧；连续 END 视为空帧忽略 |
| `ESC = 0xDB` | 帧内出现 `0xC0` → `0xDB 0xDC`；出现 `0xDB` → `0xDB 0xDD` |
| 其他字节 | 原样发送，包括 `0x00`（payload 中的 `0x00` 会由 SLIP 原样透传；它不是定界符） |

- 帧内**不会**出现裸 `0xC0`；所以 `0xC0` 是唯一帧边界。没有前导 END；接收端应容忍开头/帧间多余 END。
- **不使用 `0x00` 作链路分隔符**，也**不能**把 UART 线格式错误地当成 COBS+`0x00`（USB 的 v2 COBS 在 payload 内部，由主机 `CobsDecoder`/MCU `Agent_RxBytes` 解码）。
- 编码器只对 raw 帧做 SLIP，输出末尾追加一个 `0xC0`；不对 payload 再做 COBS、不增删 payload 尾部 `0x00`。
- 接收端 SLIP 状态机必须容忍任意分片、粘包、连帧；空帧不计数为成功帧。

### 2.5 payload：COBS v2 帧原样承载

- MCU `Agent_PortSubmit(channel, data, length)` 收到的 `data` 就是 `agent.c` 已编码的 v2 COBS 帧（含尾 `0x00`，长度 ≤489）。UART 端口**原样**把它作为 link payload；不解析、不重新 COBS、不删除尾 `0x00`、不拼接。
- 主机 `UartTransport.write(payload)` 把 payload 当不透明字节；`read()` 返回的 `frame.payload` 原样交回上层；上层直接把它喂现有 `CobsDecoder`（其 `feed()` 遇到尾部 `0x00` 会产出 raw v2 帧），再交 `agent_protocol.parse_frame`。**UART 不改变现有 v2 COBS 协议。**
- MCU 接收：link 层校验 CRC/长度/type 后，把 payload 原样交给 `Agent_RxBytes(payload, payload_len)`；后者按 COBS + `0x00` 解码/派发。坏 CRC/坏头的 payload **绝不能**进入 `Agent_RxBytes`。
- 主机侧链路层、MCU 侧链路层都不解析 v2 命令/seq；v2 的 ACK、请求匹配、会话（HELLO/PING/6 s 过期）继续由 v2 层处理。
- 图像：`AGENT_ENABLE_IMAGE=0`，不产生 `IMAGE_CHUNK`、不订阅图像、不设置 CAPS image bit。512 B 能容纳 489 B 图像帧，但**装得下 ≠ 支持**（见 §4.7）。

### 2.6 帧尺寸校对（含 LOG_SET 例外）

下表为现有 v2 帧经 COBS 后的尺寸（`COBS = raw_v2 + floor(raw_v2/254) + 2`，含尾 0；link raw = 8 + COBS + 2；典型 SLIP = raw+1；最坏 SLIP = 2×raw+1）。所有现有合法帧均 ≤ 512 B link payload：

| 帧（v2 业务） | v2 payload | COBS 帧（含尾 0） | link raw | 典型 SLIP | 最坏 SLIP |
| --- | ---: | ---: | ---: | ---: | ---: |
| ACK（2 B） | 2 | 10 | 20 | 21 | 41 |
| CAPS（34 B） | 34 | 42 | 52 | 53 | 105 |
| CAPS_EXT / READ_VALUE(4) | 4 | 12 | 22 | 23 | 45 |
| READ（5 B）/ WRITE(4B) | 5 / 9 | 13 / 17 | 23 / 27 | 24 / 28 | 47 / 55 |
| GROUP_SET（32 项×4 B） | 168 | 176 | 186 | 187 | 373 |
| GROUP_SAMPLE（32 项×4 B） | 145 | 153 | 163 | 164 | 327 |
| LOG_EVENT（192 B 文本） | 211 | 219 | 229 | 230 | 459 |
| LOG_SET（36 条规则/片，当前主机分片上限） | 476 | 实测 484；最坏 485 | 494 / 495 | 495 / 496 | 989 / 991 |
| IMAGE_CHUNK（满片，UART 不启用） | 480 | 489 | 499 | 500 | 999 |

- **LOG_SET 是“非图像最大帧”的反例**：`serial_device.py:240` 的 `configure_logs` 每片最多 36 条；36 条时 v2 payload=8+36×13=476 B，COBS 帧实测 484 B（全 0xFF 最坏 485 B）。**512 能放下**，所以本轮无需改 36 条/片；但若把 `max_payload` 降到 480，则 36 条 LOG_SET 与 IMAGE 都会超限，必须要么改 ≤35 条/片，要么回到 512。
- 最大 v2 payload 480 在 512 限制下仍有 23 B 余量（489 vs 512）。因此 `uart_transport.write()` 对任何现有 v2 合法 COBS 帧都不应报 `UartFrameTooLarge`（在 `max_payload=512` 正确配置时）；若报错，先查两端 `max_payload` 是否一致。
- `Agent_PortSubmit` 的 UART 上限检查应在 link 层：`length==0 || length > AGENT_UART_LINK_MAX_PAYLOAD`（512）→返回 -1 并计数；不要用 480 去卡 COBS 帧（那会错误拒绝 484/489 的合法帧）。v2 payload 的 480 上限仍由 `agent.c` 自己执行。

### 2.7 黄金向量（用主机原型生成，MCU 单测必须逐字节一致）

来源：`gateway/smartcar_debug/uart_transport.py` + `agent_protocol.build_frame`；生成时 `max_payload=512`。

**CRC 校验：**

```text
crc16_ccitt_false("123456789") == 0x29B1
```

**向量 A：v2 HELLO 请求（无 SLIP 转义；link seq=0，v2 seq=1）**

```text
v2 COBS payload (8 B): 02 02 02 01 01 01 01 00
link raw (18 B):       A5 5A 01 00 00 00 08 00 02 02 02 01 01 01 01 00 4D 8F
SLIP wire (19 B):      A5 5A 01 00 00 00 08 00 02 02 02 01 01 01 01 00 4D 8F C0
```

解读：`A5 5A` magic；`01` link ver；`00` type；`00 00` link seq=0；`08 00` len=8；payload 是 HELLO v2 COBS；CRC=`4D 8F` → 0x8F4D（LE）。解码后把 8 B payload 喂 `CobsDecoder` 应得到 6 B 的 v2 raw `02 00 01 00 00 00`，`parse_frame` 为 version=2、command=0、seq=1、payload 空。

**向量 B：v2 WRITE（包含 `0x00`、`0xC0`、`0xDB` 转义；link seq=0xABCD，v2 seq=0x1234）**

构造内容：写地址 `0x200000C0`、长度 4、值 `00 DB C0 DB`（仅作编解码向量）。

```text
v2 COBS payload (17 B): 06 02 04 34 12 09 02 C0 01 03 20 04 04 DB C0 DB 00
link raw (27 B):        A5 5A 01 00 CD AB 11 00 06 02 04 34 12 09 02 C0 01 03 20 04 04 DB C0 DB 00 FD 09
SLIP wire (32 B):       A5 5A 01 00 CD AB 11 00 06 02 04 34 12 09 02 DB DC 01 03 20 04 04 DB DD DB DC DB DD 00 FD 09 C0
```

- 可核对：link seq=`CD AB`→0xABCD；len=`11 00`→17；CRC=`FD 09`→0x09FD LE；payload 内末尾 `00` 保留；`C0`→`DB DC`、`DB`→`DB DD`；**唯一末尾 END**。
- 链路层不会解析出 WRITE 的含义；以上仅验证字节透明性。端到端测试再用 v2 解析确认命令/seq/地址/值。

**向量 C：边界（链路层测试，不派发 v2）**

- `payload = 0xFF × 512`（link payload 上限）→ raw 长度 522，SLIP 长度 1045，末尾 `C0`；`parse_raw_frame` 成功；`payload=513` 的 `write` 必须抛 `UartFrameTooLarge`；接收 513 的声明/数据必须 `too_large` 丢弃。
- `max_payload=512` 时 `len=512` 合法；`len=513` 在收到头部时即可判定 `too_large` 并进入丢弃到下一个 END 的状态，不得无界增长缓冲。
- 向量由主机原型生成；若主机帧格式/版本变动，先以源码常量为准并重新生成，不可只改一边。

### 2.8 同步、序号、ACK、重传、会话超时

| 问题 | 本规格语义 |
| --- | --- |
| 帧同步 | `0xC0`（END）定界；SLIP 转义保证帧内无裸 END。任意字节流中遇到 END 结束当前帧；坏帧丢弃后，**下一个 END 之后**恢复。没有字节间超时；一个缺失 END 的残帧占着解析缓冲，直到下一个 END 或链路重置。 |
| 链路 seq | 每发一帧自增（0..65535 回绕）；主机 `write(sequence=None)` 自动分配，显式 sequence 不推进主机计数器；MCU 独立分配自己的 TX seq。仅作观测/调试，**不做去重**，不用于 ACK 匹配，不假设对端从 0/连续开始；16 位回绕不算错误。 |
| ACK | **链路层无 ACK**。v2 的 ACK(5)/READ_VALUE(14)/CAPS(8)/CAPS_EXT(29)/STATS(12)/LOG_STATS(21) 仍由 v2 层按 v2 seq/命令匹配。 |
| 重传 | **链路层无重传、无自动重发**。v2 幂等查询（PING/READ/STATS/CAPS_EXT 等）可由上层决定是否重试（建议用新 v2 seq，且非本轮必须实现）；**WRITE/PERSIST 不自动重发**；HELLO 会清空订阅，不能作为普通“重试”随意重发。 |
| 发送完成 | 主机 `UartTransport.write()` 返回 = 全部 SLIP 字节已被串口后端接受（不是对端收到，更不是 ACK）；MCU 侧见 §3.5（入队 ≠ 已发；TC/DMA 完成才算完成）。 |
| 命令超时 | 现有主机 `SerialTransport.command` 默认 0.75 s；UART 集成应沿用/按实测调整，单次写 `write()` 的 `send_timeout` 默认 1.0 s（原型），两者需统一规划，不能让写阻塞久于命令超时。 |
| 心跳/会话 | 主机每 2 s 发 PING；MCU `Agent_Process` 在 6 s 无有效 v2 命令后清会话/组/LOG 选择/图像需求。UART 链路帧丢失不会立即清会话；持续丢失导致 PING 超时后主机判离线。 |
| 主机掉线判定 | 现有 `_keepalive`：PING 超时/Rejected 后 `_lost()`；UART 适配层还应在读错误/写错误时显式 close/重连；不得自动切到无 CRC 或别的链路。 |
| 重复帧 | 重复的合法 v2 帧会照常派发（例如重复 PING 会得到两个 ACK）；MCU **不按链路 seq 去重**。重复 WRITE 的重放风险由上层“不自动重发 + 读回”处理。 |

**超时常量（原型/现有）一览：**

| 位置 | 值 | 说明 |
| --- | ---: | --- |
| 主机 `UartTransport` `poll_timeout` | 0.05 s | 读线程轮询串口超时 |
| 主机 `write_timeout` | 0.2 s | 传给 pyserial 的单次写超时 |
| 主机 `send_timeout` | 1.0 s | 整帧写 deadline，含等待 TX 队列/占用 |
| 主机 `rx_queue_size` / `tx_queue_size` | 256 帧 / 8 写者 | 满时丢最旧解码帧并计 `rx_dropped`；TX 超限则 `backpressure_timeouts` |
| 主机 v2 `command` 超时（`serial_device.py`） | 0.75 s | 网关现有值，UART 适配应保持一致或更明确 |
| 主机 PING / 会话过期 | 2 s / 6 s | 现有 `_keepalive` 与 `agent.c` |
| MCU 单帧 TX 超时 | `max(100 ms, ceil(wire_bytes×10000/baud)+50 ms)`，上限 500 ms | 建议值；`wire_bytes` 为实际 SLIP 字节数；见 §3.5 |
| MCU 服务任务周期 | ≤1 ms 调度或事件驱动；至少每 1–5 ms | 见 §3.4/§4.8 |

> 说明：主机原型默认 `send_timeout=1.0 s` 大于现有 v2 命令 0.75 s。UART 接入 Workbench 时应让一次请求的写超时 + 等待响应总预算 ≤ 命令超时，或明确失败后重建连接；原型默认值不是最终网关参数。

### 2.9 错误、丢弃与重同步状态机（两端同构）

接收端（MCU 侧；主机 `UartFrameDecoder` 已按同样边界实现）：

```text
on_byte(b):
  if b == 0xC0:
      if discard: reset_parser(); return                 // 坏帧后：结束丢弃，下一个 END 后恢复
      if escaped: count(bad_escape); reset_parser(); return
      if raw_len == 0: return                            // 空帧/连续 END 忽略
      frame = validate(raw)
      if frame.bad: count(frame.reason); return          // 整帧丢，不派发
      deliver(frame.payload); increment rx_frames
      return
  if discard: return
  if escaped:
      escaped = false
      if b == 0xDC: b = 0xC0
      elif b == 0xDD: b = 0xDB
      else: count(bad_escape); discard = true; return
  elif b == 0xDB: escaped = true; return
  append raw, b
  if raw_len >= 8 and header not checked:
      if magic != A5 5A or version != 01: discard = true; count(bad_header)
      elif payload_len > max_payload: discard = true; count(too_large)
      else header_checked = true
  if raw_len > max_raw: discard = true; count(too_large)
```

`validate(raw)` 在 END 时检查：`len(raw) >= 10`；magic/version；`payload_len ≤ 512`；`len(raw) == 10 + payload_len`（否则 `bad_length`）；CRC（否则 `bad_crc`）；`frame_type == 0`（否则 `bad_type`，本规格新增）。**任何失败都不得调用 `Agent_RxBytes`/v2 派发。**

| 事件 | 处理 | 计数 | 对 v2 会话 |
| --- | --- | --- | --- |
| 坏 magic/version/header | 整帧丢弃，进入 discard-until-END | `bad_header` | 不变 |
| 声明长度 >512 / 缓冲超 522 | 丢弃到下一个 END，提前停止接收 | `too_large` | 不变 |
| 长度与 payload_len 不一致/过短 | 整帧丢弃 | `bad_length` | 不变 |
| 非法 ESC 序列 / ESC 紧邻 END | 整帧丢弃，直到下一个 END | `bad_escape` | 不变 |
| CRC 不匹配 | 整帧丢弃，**不派发** | `bad_crc` | 不变 |
| `frame_type != 0` | 整帧丢弃 | `bad_type`（本地） | 不变 |
| 空帧/重复 END | 忽略 | 不计成功帧 | 不变 |
| 错误后下一个 END | 清空丢弃状态，恢复解析 | — | 后续合法帧正常 |
| RX 环溢出 | 见 §3.6；置溢出、计 `rx_overflows`、epoch++、丢到 END、通知 `Agent_Init` | `rx_overflows`、`link_resets` | 清空（重连/HELLO） |
| MCU TX 超时/中止 | 见 §3.5；`timeouts++`、epoch++、发 END 收尾、通知 `Agent_Init` | `timeouts`、`link_resets` | 清空（重连/HELLO） |
| 主机 `UartSendTimeout` / 写错 | 上层 close/重连；MCU 可能只收到残帧→按坏帧丢 | 主机 `send_timeouts`/`backpressure_timeouts`/`write_errors` | 主机 pending 失败；不得自动重放 WRITE |
| 主机读超时/读线程错误 | `read()` 返回 None / 抛 `UartReadError`；队列满丢最旧并 `rx_dropped` | `rx_dropped`、`read_errors` | 上层判离线/重连 |
| 主机 v2 请求超时 | 丢弃 pending future；按上层策略处理；WRITE/PERSIST 不自动重发 | 上层计数 | 重连/HELLO 清理 |
| 重连/上电 | 两端清解析器和 RX 队列；v2 重新 HELLO；比较 build/boot；旧组代次失效 | 主机 `open_count` 等；MCU `link_resets` 视路径 | 新会话 |

**重同步要点：** END 是唯一硬边界；错误帧后不需要额外“清空 UART 硬件缓冲”。若 MCU 在 TX 中途超时，先发一个 `0xC0` 关闭已发出的残帧，使对端在下一个 END 丢弃残帧；若外设已挂死则重新初始化 UART，由主机重连时重同步。主机 `open()` 会 reset decoder/清 RX 队列（计数保留）；旧内核缓冲残字节可能在首个 END 前造成 `bad_header`，属可恢复错误，不允许因此触发写/Flash。

### 2.10 与 USB CDC v2 的差异

| 维度 | USB CDC（现状，保持） | UART 回退（本规格，未实现） |
| --- | --- | --- |
| 物理接口 | USB CDC 虚拟串口 | TTL UART，8N1，无流控 |
| 打开/唤醒 | `serial_device.py::_open` 调 `wake_cdc_port`（DTR/RTS 序列）；厂商 `usb_cdc_com_open_flag` hack | **不调用 `wake_cdc_port`，不切 DTR/RTS，不依赖厂商标志**；只开串口/设 baud/8N1 |
| v2 帧（业务） | 同一 v2 头/COBS/尾 `0x00` | **完全相同**，作为 link payload 原样承载 |
| 外层完整性 | 无 CRC | SLIP + 8 B link 头 + CRC-16/CCITT-FALSE |
| 定界 | `0x00`（COBS 编码保证帧内无 0） | SLIP `0xC0`（payload 内可含 `0x00`；`0xC0/0xDB` 被转义） |
| 链路头/seq | 无；只有 v2 头内 seq | 有 8 B link 头；独立 u16 seq，仅观测 |
| 最大线上帧 | v2 COBS 最大 489 B（USB 一次发送上限 511 B，可合并多帧） | link payload 最大 512 → raw 522 → SLIP 最坏 1045 B；**每帧一个 v2 帧，不合并** |
| ACK/重传 | 无链路 ACK/重传；v2 ACK/超时 | 相同（无链路 ACK/重传/去重） |
| 图像 | RT1064 USB 可启用；1 kHz/30 FPS 等历史能力 | **关闭**（`AGENT_ENABLE_IMAGE=0`，CAPS image bit=0）；512 可装入单帧也不代表 30 FPS 可行 |
| TX 调度 | StreamBuffer（控制 2 KiB/遥测 6 KiB/图像 16 KiB）；`tx_task` 可把多帧合并到一个 ≤511 B USB 发送；10 ms USB 超时；`app_usb_send_timeout` 等发送完成信号量 | 有界帧队列（建议 control/telemetry 分离）；一帧一 link；逐帧等 TC/DMA 完成或超时；控制优先；无 511 B 合并 |
| 流控 | USB 自带流控 + 厂商驱动；发送等待信号量 | 无硬件流控；bounded 队列/丢帧计数 + 链路预算；RX 环溢出复位；不依赖 RTS/CTS |
| 能力/降级 | 按 USB 实测/历史能力 | 默认只保留基础 Watch/READ/短录/RAM 写；LOG/PERSIST 默认关；高率 VOFA/长录/LOG 洪泛按 §4 门控；image 恒关 |
| 构建 | E18 现有 `e18_freertos_debug` USB 路径 | 独立 UART 构建/源列表（`AGENT_LINK=UART` 或等价方式）；USB 帧、驱动、唤醒不回归 |

**明确禁止：** 把 UART 做成“无 CRC 的 USB 兼容串口”；在 UART 上复用 `_open` 的 `wake_cdc_port`/DTR/RTS 序列；在 UART 构建中链接 USB 厂商驱动/`usb_cdc_com_open_flag`；用 USB 的 511 B/10 ms/1 kHz/图像指标冒充 UART 能力。

### 2.11 DTR/RTS 与 `wake_cdc_port` 的明确禁止

- `gateway/smartcar_debug/agent_protocol.py::wake_cdc_port` 是 RT1064 USB CDC 专有唤醒（DTR/RTS 同降同升 + `reset_input_buffer`）；UART 路径**不得调用**、不得设置 `port.dtr/rts`、不得做 `reset_input_buffer` 唤醒。
- 主机原型 `UartTransport` 已遵守：只把 `port/baud/timeout/write_timeout` 传给串口后端，不访问 DTR/RTS/wake；`_pyserial_factory` 不传控制线参数。
- 现有 `serial_device.py::_open` 仍然**无条件**调用 `wire.wake_cdc_port(connection)`（当前 USB 基线行为）。UART 接入时必须先分支：UART 只打开/配置 8N1，不走该调用；不要修改 USB 路径的唤醒行为。
- 硬件提醒：部分 USB-TTL/板载转接器在打开串口时 OS 可能默认拉高 DTR/RTS；若 DTR 接到 MCU 复位/BOOT 脚会导致复位。接线时确认/隔离；不要用 DTR/RTS 做流控或唤醒。打开后先用只读 HELLO/PING 验证不会复位，再试读写/图像无关功能。
- MCU 侧也不得等待 DTR/RTS、USB 枚举或 `usb_cdc_com_open_flag`；上电即初始化 UART，按 v2 会话流程响应。

---

## 3. MCU 端口实现与移植清单

### 3.1 RT1064 参考文件（现状与用途）

| 文件 | 现状/用途 | UART 构建处理 |
| --- | --- | --- |
| `E18/code/port/rt1064/agent_port.c/.h` | 现有 USB 参考端口：`Agent_PortStart`、`Agent_PortSubmit`、`Agent_PortIdentity`、`Agent_PortRead/Write/MemoryAllowed`、`Agent_PortLock/Unlock`、`TxStats`；TX 任务/采样任务/日志队列；StreamBuffer 2/6/16 KiB；USB 发送 511 B/10 ms | **不直接用于 UART**；复制/参考初始化、sample_task、identity/read/write/lock/stats 的语义；新建 `E18/code/port/rt1064_uart/agent_port.c/.h` |
| `E18/user/src/main.c` | `Agent_Init()`→(Flash 恢复)→`app_usb_init()`+`Agent_PortStart()`→创建 led/usb/dsp 任务；`usb_task` 调 `Agent_Process`/`Agent_RxBytes`/`CheckLink/RxOverflow` | UART 构建用 `Agent_UART_Init()` 替换 USB 初始化；不再创建 `usb_task`/调 `app_usb_*`；保持 `Agent_Init` 与 flash 恢复顺序；`sample_task` 由 UART 端口/等价代码创建 |
| `E18/code/port/rt1064/app_usb.c` | USB 应用层：RX 环形（1024 B）+ 任务通知、TX 完成信号量、`app_usb_send_timeout`；驱动 `usb_cdc_com_open_flag` hack | **仅参考模式**，不编译进 UART 构建；不复制 `usb_cdc_com_open_flag` |
| `E18/user/src/isr.c` | 现有 LPUART1/2/3/4/5/6/8 中断。LPUART1=debug（可选中断），LPUART4=FlexIO 摄像头/GNSS，LPUART5=摄像头，LPUART8=无线；**LPUART2/3/6 目前为空实现** | 选定一个空闲 LPUART 后，在该文件/端口里加自己的 ISR；**不能与现有 handler 重名**；清正确的状态标志；不要复制“只清 overrun”就当作完整错误处理 |
| `E18/user/inc/FreeRTOSConfig.h` | tick 1 kHz；`configLIBRARY_MAX_SYSCALL_INTERRUPT_PRIORITY=2`；`configPRIO_BITS=4`；静态分配可用；堆 256 KiB；StreamBuffer/Queue 可用 | ISR 调 `FromISR` API 时数字优先级必须 ≥2（详见 §3.4）；不要改全局配置来迁就某个 ISR |
| `libraries/zf_driver/zf_driver_uart.c/.h` | 逐飞串口驱动：`uart_init` 对选定实例设 8N1、用 `BOARD_DebugConsoleSrcFreq()`；`uart_write_buffer` 先等 `TDRE` 再 `LPUART_WriteBlocking`（阻塞、无超时）；`uart_rx_interrupt/uart_tx_interrupt` 只开基本中断；`uart_read_byte` 阻塞 | **不要直接放在任务/ISR 的实时路径**（阻塞且无完成/超时语义）；仅可用于低速 bring-up；正式端口用 SDK `fsl_lpuart`/`fsl_lpuart_edma` 或自写中断/DMA 适配；保持 zf 驱动文件本身不被修改 |
| `libraries/sdk/drives/fsl_lpuart.c/.h`、`fsl_lpuart_edma.c/.h`、`fsl_edma.c/.h`、`fsl_dmamux.c/.h` | 已在 `E18.cproject.yml` 源列表中；SDK LPUART/eDMA 能力 | UART 端口可基于它们实现非阻塞 TX/RX、TC 中断、DMA；核对外设实例/时钟源/IRQ 名/DMA 通道 |
| `E18/E18.csolution.yml`、`E18.cproject.yml`、`E18/tools/build.ps1`、`update-log-index.ps1`、`update-build-id.ps1` | 构建/日志/构建 ID 后处理；当前只定义 USB 源列表与 E18 的 LOG/STATS/PARAM_FLASH 宏 | 新增 UART 源文件/构建配置；新文件会被自动纳入 build ID；若改 target/输出路径须同步脚本；不要手改 `smartcar_build_id.h` |
| `examples/baremetal/agent_loop.c/.h` | 无 RTOS 的最小轮询适配参考；`Agent_Board_TrySend` | 仅在裸机方案使用，按 §1.4 加 UART 链路层；不是 RT1064 验收路径 |
| `examples/rt1064/*` | 旧隔离示例；不用于正式工程 | 不跟随修改 |

**初始化/接线顺序（RT1064 UART 参考）：**

1. 时钟/引脚/调试 UART 初始化（沿用板级）；`Agent_Init()`；
2. 若启用持久化：`Agent_RestoreParameters()`（在业务默认值之后、任务/通信之前）；
3. `Agent_UART_Init(&config)`：LPUART 8N1/波特率、RX/TX 环/队列、静态任务；**不要调用 `app_usb_init()`/`Agent_PortStart()`**；不要同时链接 `agent_port.c`；
4. 创建应用任务，启动调度器；RX 任务/服务开始运行；主机打开串口发 HELLO。

### 3.2 UART 构建配置与 build ID

**每个 MCU 构建只启用一种物理链路**，不要在同一镜像里同时链接 USB 和 UART 两套 `Agent_Port*`。

建议的 UART 默认 profile（实现时写入 UART 构建配置/目标 define；USB 构建保持现有值）：

| 宏 | UART 默认建议 | 理由 |
| --- | --- | --- |
| 链路选择 | `AGENT_LINK=UART`（等价宏名实现时定；`USB_CDC` 默认） | 每个构建单一物理链路；`agent.c` 不因链路增加命令 |
| `AGENT_ENABLE_IMAGE` | **0（必须）** | 不编译图像任务/队列；CAPS bit4=0；不宣称 image |
| `AGENT_ENABLE_STATS` | 1 | 保留 `STATS` 与诊断；11×u32 不变 |
| `AGENT_ENABLE_LOG` | **0（默认）**；要验证 LOG 时显式 1 | 原型/未验证；开启必须遵守 §4.6 限速与预算 |
| `AGENT_LOG_FROM_ISR` | **0（默认）**；若开启必须完成上下文/优先级验证 | 避免低优先级/系统异常误用 FromISR；E18 现有 USB 目标是 1，UART 需覆盖为 0 |
| `AGENT_ENABLE_PARAM_FLASH` | **0（默认，UART 基线不提供 PERSIST）**；显式启用时须另测 | 避免 Flash 擦写阻塞 RX/超时；PERSIST 不在本轮 UART 能力基线 |
| `AGENT_LINK_UART_MAX_PAYLOAD`（建议名） | 512 | 与 host `max_payload` 一致；不是 v2 的 480 |
| `AGENT_UART_RX_RING_BYTES` | 4096（2048 为绝对下限） | 见 §3.6/§4.8；2048/4096 均按 2 的幂 |
| `AGENT_UART_TX_WIRE_BYTES` | ≥1045（建议 1046/1056） | 最坏 SLIP 帧；一帧在途，缓冲不复用直到完成 |
| `AGENT_UART_RX_RAW_BYTES` | ≥522 | 等 END 校验后再派发；若流式校验可省，但本规格建议整帧缓冲 |

- 现有 `E18.csolution.yml` 在 target 级设置了 `AGENT_ENABLE_LOG=1`、`AGENT_LOG_FROM_ISR=1`；`E18.cproject.yml` 设了 `SMARTCAR_ENABLE_FLASH=1`、`AGENT_ENABLE_PARAM_FLASH=1`。UART 构建必须显式覆盖（否则 CAPS_EXT 会宣称 LOG/PERSIST 并进入未验证路径）；USB 构建不受影响。
- **源列表**：UART 构建必须移除 `agent_port.c`、`app_usb.c`，加入 `agent_uart_wire.c`、`E18/code/port/rt1064_uart/agent_port.c`（及可选 `app_uart.c`）；`agent.c`、`agent_log.c`（可编译但宏裁剪）、`agent_image.c`（宏裁剪）可保留在列表。不能在 cproject 中同时包含两套端口导致重复符号。
- **日志/构建脚本**：若新增 target 名/输出目录，需同步 `E18.csolution.yml` 的 `$elf(...)`、`E18/tools/update-log-index.ps1` 的 AXF/compile_commands/输出路径和 `build.ps1` 的目标名；否则 `GenerateLogIndex` 可能找不到产物或日志目录与实际 AXF 不一致（见 `rt1064.txt`）。若沿用 `e18_freertos_debug` 名称切换配置，需在 README/操作说明写清当前构建是 USB 还是 UART，避免把 USB LOG 目录绑定到 UART 固件。
- build ID 由构建前输入指纹自动生成，新增 `E18/code`/`user` 源文件会自动纳入；换 UART 配置后 build ID 改变是正常现象。烧录前仍须 `build.ps1` 全量 `-r` 重建并核对 AXF/索引/日志/固件五者一致；UART 默认 LOG=0 时日志目录可能没有可订阅点，不能拿 USB 的日志目录当匹配证据。

### 3.3 RT1064 外设、引脚、驱动与 ISR 注意点

**选口与引脚（必须按实际底板核对，不能照抄型号猜）：**
- `isr.c` 中 LPUART2、LPUART3、LPUART6 当前是空 handler；LPUART1（debug）、LPUART4（FlexIO 摄像头/GNSS）、LPUART5（摄像头）、LPUART8（无线模块）已被占用。**候选只有 2/3/6，且仍需核对引脚冲突**。
- `RT1064智能车推荐引脚分配.txt` 里：推荐串口 TX B12/RX B13 是 LPUART1；无线转串口 D16/D17（LPUART8）；B18/B19 与 ADC 重叠（LPUART2 候选）；B2/B3 与 TFT 使用区域重叠（LPUART6 候选）；LPUART3 的 B22/B23/C8/C9 也要按摄像头/其他外设占用核对。**最终 TX/RX 引脚、电平、共地、是否与调试口冲突，必须按目标底板原理图/实测确定。**
- 逻辑电平：3.3 V TTL，TX↔RX 交叉、共地；不要直接接 RS-232 电平；长线/高波特率需评估信号质量。转接器需支持目标波特率；pyserial/内核接受 3 Mbaud 参数不等于转接器实际支持（1.5M/3M 逐档实测）。
- 不要把 UART 端口选到 `DEBUG_UART` 上（除非明确放弃调试日志）；不要与摄像头/无线/Flash 引脚冲突。

**驱动与中断：**
- `zf_driver_uart.c` 的 `uart_write_byte/buffer` 是**阻塞轮询**（等 `LPUART_STAT_TDRE_MASK` 后 `LPUART_WriteBlocking`），无超时；`uart_read_byte` 阻塞；`uart_init` 用 `BOARD_DebugConsoleSrcFreq()` 作时钟；`uart_rx_interrupt` 只开 `RxDataRegFull` 中断。**不要**在高优先级任务/ISR 中调用这些阻塞函数，也不能把 `TDRE` 当成“最后一个 stop 位已发完”（TC）。
- 正式 UART 端口建议直接用 SDK `fsl_lpuart` + `fsl_lpuart_edma`/`fsl_edma`（已在工程源列表中）或自写中断适配：RX = FIFO 阈值/接收中断或 eDMA + IDLE；TX = 写 FIFO/中断或 eDMA，完成后以 **TC（Transmission Complete）** 作为“发送完成”；如用 DMA，注意 DMA 完成≠最后一位移出，且缓冲复用必须在 DMA 读完/TC 之后。
- 新 ISR 只能做：读数据寄存器/FIFO → 写 RX 环；清对应的 W1C 状态标志（RX overrun 必须清；按需处理 noise/framing/parity/IDLE）；置溢出标志；可发 `FromISR` 通知。**不得**在 ISR 调用 `Agent_RxBytes`、`Agent_PortSubmit`、`Agent_Init`、`Agent_UART_Service`、`malloc`、`printf`、Flash 或任何可能阻塞的调用。
- 如果直接复用 `isr.c` 里现有的 LPUART2/3/6 handler 位置：替换对应空 handler 的实现（并避免与 SDK 自己的 `LPUARTx_DriverIRQHandler` 重复定义）；不要复制“只判断 RxDataRegFull + 无条件清 overrun”的模板而忽略错误标志/TC。若使用 eDMA，还要接 DMA 通道中断并清 DMA 的 DONE/ERROR 标志；检查 `fsl_lpuart_edma` 的 IRQ 绑定。
- NVIC 优先级：若 ISR 调 `xSemaphoreGiveFromISR`/`vTaskNotifyGiveFromISR`/`xQueueSendFromISR`，数字优先级必须 **≥ `configLIBRARY_MAX_SYSCALL_INTERRUPT_PRIORITY`（本工程为 2）**；建议 LPUART/DMA 用中低优先级（例如 4–6，具体按系统实测）。优先级 0/1 的 ISR 只能写环形/标志，不得进入任何 `Agent_PortLock` 保护的共享状态或调 FreeRTOS API。不要在 `Agent_PortLock` 临界区里等待 UART/Flash。
- 调度器启动前不要使能从 ISR 调 `FromISR` API 的 RX 中断；可先使能外设但只写环，或在首个 RX 任务里再使能 NVIC。若采用“ISR 只写环、RX 任务 1 ms 轮询”，则 RX ISR 不需要 FreeRTOS 调用，最简单也最稳。
- 缓存一致性（Cortex-M7）：DMA 写 RX 缓冲/读 TX 缓冲时，缓冲放非缓存区（如 DTCM/非 cacheable OCRAM 段）或在启动 DMA 前 clean TX、取数据前 invalidate RX（`SCB_CleanDCache_by_Addr`/`SCB_InvalidateDCache_by_Addr`）；长度/对齐按 cache line 处理。未验证前不要假设 D-Cache 一致。
- 时钟/波特率：确认 LPUART 实例的时钟源与 `BOARD_DebugConsoleSrcFreq()` 是否一致；计算实际分频误差（高波特率尤其重要）；记录实测波特率/误差。不要只复制 `uart_init` 的时钟假设到所有实例。
- 硬件流控：本轮**不启用** RTS/CTS（引脚有限/未验证）；不要用 DTR/RTS。若未来启用，需单独测试且协议层无窗口协商。

### 3.4 RTOS 任务、队列、缓冲区建议

| 组成 | 建议 | 说明 |
| --- | --- | --- |
| 采样任务 | 优先级 5，1 kHz，同现有 `sample_task`；DWT/tick 计时；`Agent_SampleV2`；统计 missed/interval | 不要因 UART 发送阻塞；`Agent_PortSubmit` 只做非阻塞入队；队列满丢遥测并计 `dropped[1]` |
| RX 服务任务 | 优先级 4（高于 TX，低于采样）；周期 ≤1 ms 或事件驱动（通知+1 ms 超时）；调 `Agent_UART_Service(now_ms)`；处理 CheckLink | 必须持续 `Agent_Process` 以 6 s 过期；不得阻塞于 TX/Flash（PERSIST 默认关） |
| TX 任务 | 优先级 3（同现有 USB TX）；控制队列优先，其次遥测/告警日志/普通日志；一次只发一帧 | 等 TC/DMA 完成信号量；超时/错误按 §3.5 复位；不合并多帧、不阻塞采样 |
| 应用任务 | LED/DSP 等保持原优先级 | 不要在新端口里抢控制周期；按实测调整 |
| RX 环 | 4096 B（下限 2048），SPSC，2 的幂；ISR/DMA 为唯一写者，RX 任务为唯一读者 | 2048 B 在 3 Mbaud 仅约 6.8 ms 余量；4096 约 13.7 ms。建议 4096，必要时 DMA + 更大环；满则 sticky overflow，不覆盖旧数据 |
| control TX 队列 | 建议 4 槽；每槽存完整 COBS payload（≤512）+长度，或等价 StreamBuffer record | 保证 ACK/CAPS/READ_VALUE 优先；队列满则丢新帧并 `dropped[0]++`；不要无限扩容 |
| telemetry TX 队列 | 建议 8 槽；同上 | 满则丢新样本（保留先入队的旧帧），计 `dropped[1]`；高率时按预算和丢弃率降档 |
| TX 序列化缓冲 | 静态 `uint8_t tx_wire[1046]`（≥1045）；一帧在途 | 发送完成/中止前不得复用；若 DMA 用单独 buffer 更要注意所有权；**不要**边编码边让 DMA 读同一可变缓冲 |
| TX 完成信号量 | 二值信号量（静态）；启动前清空；TC/DMA 完成 ISR 中 `FromISR` give | 只有 `Agent_UART_OnTxDoneFromIsr` 释放；不要用 `xSemaphoreGive` 在 ISR 里调；按需 `portYIELD_FROM_ISR` |
| 结构体/任务栈 | 静态分配优先；记录 high-water mark/栈余量 | 不要求照抄 RT1064 的 512/1024 数值；实测栈余量并留裕量；不要使用大数组局部变量（TX 缓冲/RX 缓冲必须静态） |
| WFI/空闲 | TX 任务可 `xSemaphoreTake(wake_tx, portMAX_DELAY)`；RX 任务用通知+1 ms 超时 | 不要用 `vTaskDelay(1)` 忙等造成 3 Mbaud 下 RX 环溢出 |

**推荐队列数据结构：**固定槽 `xQueueCreateStatic`（元素 `{uint16_t len; uint8_t payload[512];}` 或等价）最便于一帧一槽与整帧丢弃；也可用 StreamBuffer + record 头，但必须能原子取出一整帧且不会部分消费。`Agent_PortSubmit` 用 `xQueueSend(..., 0)`（不阻塞）；`Agent_PortSubmit` 只允许任务上下文调用。`agent.c` 的调用点是 RX 服务任务（ACK/CAPS/READ_VALUE 等）和采样任务（GROUP_SAMPLE）；图像任务在 UART 构建裁剪。日志由 TX 任务用 `Agent_LogNext` 取出后走同一链路发送，不经 `Agent_PortSubmit`。均不是 ISR。若未来要从 ISR 调，必须新增 `FromISR` 分支并满足优先级约束，本轮不允许。**队列项应带 epoch（或等价校验）：TX 发送前发现 epoch 已变则整帧丢弃、不发送**，参考 `agent_port.c` 的 `pending_epoch != active_epoch` 逻辑；这样 RX 溢出/TX 超时后旧会话遥测不会混入新会话。

### 3.5 TX 发送完成、超时与链路复位（MCU）

1. TX 任务从队列取一帧（控制优先），分配 link seq（自增，16 位回绕），组 raw（不包含 SLIP 转义）：`A5 5A 01 00 | seq LE | len LE | payload | CRC LE`。
2. 调 SLIP 编码到静态 `tx_wire`；长度必须 ≤1045；对 `len`、payload 上限 512 做断言/检查；不得发送超出 link 上限的帧。
3. 清 TX 完成信号量（`xSemaphoreTake(...,0)`），启动 UART 发送（写 FIFO/中断或 eDMA）；记录 `wire_bytes`。
4. 等 `Agent_UART_OnTxDoneFromIsr`（TC/DMA 完成）给出信号量，超时 `timeout_ms = max(100, ceil(wire_bytes*10000/baud)+50)`，上限 500 ms。建议在启动/每次发送前读 tick/超时时间，按实际 `wire_bytes` 计算；不要沿用 USB 的 10 ms 固定值。
5. **成功**：释放当前缓冲，`tx_frames++`；若该帧是日志（`Agent_LogNext` 取出），此时才调用 `Agent_LogSent(1)`；继续下一帧。
6. **超时/驱动错误**：`stats.timeouts++`（本地 `tx_errors++`）；在临界区 `epoch++`；中止 UART 发送（关 TX 中断/DMA、清待发 FIFO，必要时重新初始化 LPUART）；如仍可发送，补发一个 `0xC0` 以结束对端可能收到的残帧；丢弃/清空当前 epoch 的旧 TX 队列（避免复位后还发旧会话帧）；调用/标记 `Agent_UART_CheckLink()` 将返回 false。**不要自动重发该帧**；主机 v2 命令会超时，随后按上层策略重连/HELLO。
7. 应用/服务遵循现有 `main.c` 模式：

```c
Agent_UART_Service(now_ms);
if (!Agent_UART_CheckLink()) {
    Agent_Init();             /* 清 v2 会话/组/LOG/图像需求；UART 端口已重置 SLIP 解析器与旧 epoch 队列 */
}
```

`Agent_UART_CheckLink()` 语义与 `check_link()` 相同：发现 epoch 与上次不同则记一次 `link_resets` 并返回 false；端口在返回 false 前已复位 SLIP 解析器和丢弃状态（不清累计错误计数），应用随后调用 `Agent_Init()`。不要从 ISR 调 `Agent_Init`。TX 超时同时置 `stats.timeouts`，RX 溢出置 `rx_overflows`；两者都使旧会话失效，并且**都要求 TX 任务丢弃旧 epoch 队列/在途旧帧**（由 epoch 标记与 CheckLink 复位共同保证）。不要让 `Agent_Init()` 与 TX 任务并发清队列产生竞态；`Agent_PortLock` 只保护很短的索引/标志操作，不能在临界区等 TX 完成。

**发送完成的层次（不要混）：**
- `Agent_PortSubmit == 0`：仅表示进入本地 TX 队列；
- `Agent_UART_OnTxDoneFromIsr`/TC：最后一个 stop 位已发出；若 DMA 完成回调早于 TC，只能证明缓冲已被 DMA 读完（缓冲可复用），**不能**当作链路“发完”或提前调用 `Agent_LogSent`；必须等 TC；
- 主机 `write()` 返回：全部 SLIP 字节被主机串口后端接受（OS 缓冲/驱动），**不是** MCU 收到，更不是 ACK；
- 主机 v2 请求成功：收到匹配的 v2 ACK/响应帧并校验通过。
**任何一层都不能替代下一层。**

### 3.6 RX 缓冲、溢出、重同步与流控（MCU）

- RX 环建议 4096 B（见 §3.4）；ISR/DMA 只写，`Agent_UART_Service` 只读。写数据后、发布 `head` 前加内存屏障（`__DMB()` 或等价）；读 `head` 后、消费前加屏障；不要只依赖编译器 `volatile` 的顺序假设。用单生产者/单消费者索引（`head/tail` 单调计数，`& (size-1)`）与 `volatile`/原子读写；索引更新可用很短临界区，但不能在临界区里做 UART 读写/解析。
- ISR 入环时环满：置 `overflow_sticky=1`，丢弃后续字节（不覆盖未读数据），不调用 FreeRTOS/`Agent_*`；可选 `FromISR` 通知（优先级 ≥2）。不要为等空间而阻塞 ISR。
- `Agent_UART_Service` 每次检查 `overflow_sticky`：若是，调用 `Agent_UART_RxOverflow()`（`rx_overflows++`、`epoch++`、`command_epoch` 由 CheckLink 比较），清除溢出标志，复位 SLIP 解析器并进入 discard-until-END（或直接丢弃环内到下一个 END 的字节，避免把残帧当新帧）；返回后由应用 `Agent_Init()` 清会话。若下一个帧之前丢掉了它的 END，最坏丢失到下一个 END 的一帧；重同步后继续。**不要在溢出后继续把旧环内容喂 `Agent_RxBytes`**。
- `Agent_UART_CanReceive()` 定义（供轮询/DMA 喂入判断）：ring 剩余空间 ≥ 一个最坏 raw 帧（522 B）或至少 ≥ 一个 chunk，且无 overflow；它不是线上流控信号。无 RTS/CTS，主机不会因为 MCU 环满而暂停；依靠 30% 余量、预算限制、4096 B 环和丢弃计数；过载时按 §4 降档/拒绝新需求，不能无限缓存。
- 坏帧重同步见 §2.9：坏 CRC/头/长度/转义只丢帧，**不清会话、不 bump epoch**；只有 RX 环溢出或 TX 超时才 link reset。这样偶发噪声不会清掉 Watch/LOG 配置；但若坏帧持续到 6 s 无有效命令，会话仍会按 v2 规则过期。
- 不需要 `reset_input_buffer` 之类的“清空整个 UART 硬件 FIFO”操作作为正常重同步手段；END 足够。链路复位/重开时可清空环并重置解析器；统计保留（或按实现明确口径）。
- 无硬件流控；主机 `rx_queue_size=256` 是主机侧另一道有界队列（满丢最旧、`rx_dropped++`），与 MCU RX 环不是同一个。主机慢/暂停读不会通过线路通知 MCU；MCU 按预算发送，超出则丢/计数。

### 3.7 时间、锁、内存、身份、统计的映射（保留扩展）

- `Agent_LogPortTimeUs()`：DWT `CYCCNT` 累积回绕差值，64 位；只用于 LOG 记录时间；RT1064 保持现有实现。若 UART 不用 LOG，仍可用同一 DWT 给采样 `now_us`；`now_ms` 用 tick。其他芯片用单调 64 位计时器，注意溢出/回绕；会话过期用毫秒差（`now_ms - last` 的无符号比较/有符号处理按现有 `agent.c` 的 6 s 逻辑，32 位回绕安全）。
- `Agent_PortLock/Unlock`：保持 RT1064 `taskENTER_CRITICAL`（任务上下文）；不包 UART 阻塞发送/接收；**不要在 ISR 调用**（ISR 内如需原子索引用 `taskENTER_CRITICAL_FROM_ISR` 或单生产者/单消费者无锁设计）。跨芯片用等价短临界区/原子索引；不要用全局关中断覆盖 UART 长发送。
- 内存白名单/Read/Write：RT1064 原样；其他芯片按链接脚本替换，并同步网关白名单；字节序按 CAPS/目标。UART 链路不改变这些。
- Identity：build ID 来自自动构建头；boot token 每次上电不同（现有公式 `(tick<<32)|DWT->CYCCNT|1` 仅参考，确保非 0/唯一/不因重连复用）；`big_endian` 如实填。重连后主机核对 build ID/boot token；boot 变化意味着新上电，不是普通重连。
- `Agent_PortStats` 映射：

| 字段 | UART 填充 |
| --- | --- |
| `dropped[0]` / `dropped[1]` | control / telemetry 队列拒收或超限丢弃数；`dropped[2]=0`（image 不编译） |
| `peak_bytes[0]` / `[1]` | 对应队列峰值占用（payload 或槽字节，口径固定并记录）；`[2]=0` |
| `timeouts` | UART TX 单帧超时/中止次数（`Agent_UART_OnTxDoneFromIsr` 未在 deadline 前到） |
| `link_resets` | `Agent_UART_CheckLink()` 观察到 epoch 变化的次数（RX 溢出/TX 超时/复位路径） |
| `rx_overflows` | RX 环溢出的次数（sticky flag 被服务任务确认时计一次，不重复计） |
| `missed_sample_ticks` / `max_interval_us` | 采样任务按现有 RT1064 方式统计；UART 发送不得阻塞采样 |
| 本地 link 错误 | `bad_crc/bad_header/bad_length/bad_escape/too_large/bad_type/tx_errors` 走 `Agent_UART_LinkStats`，不占 v2 `STATS` 11 字段 |

- 主机 `uart_transport.state()["errors"]` 的 `bad_crc/bad_length/bad_header/bad_escape/too_large/rx_dropped/send_timeouts/...` 与 MCU 本地计数分别汇总；上报/UI 时需同时看 Host 解码计数与 MCU `STATS`，不要只看一边。

### 3.8 换芯片/平台时的替换点

| 替换点 | 说明 |
| --- | --- |
| 纯链路编解码 `agent_uart_wire.c/.h` | **原样复用**；SLIP/CRC/raw 校验与平台无关；用 §2.7 向量和 fuzz 回归 |
| 外设初始化 | 换成目标芯片 UART/LPUART/USART 驱动；8N1、无流控、波特率时钟/分频；检查 FIFO/DMA/IRQ 名与时钟源 |
| RX 数据入口 | 换 ISR/DMA→`Agent_UART_OnRxByteFromIsr/Block`；保留 SPSC 环、溢出置位、缓存一致性；低优先级/裸机可用轮询 |
| TX 开始/完成 | 换为芯片的 TC/DMA 完成回调→`Agent_UART_OnTxDoneFromIsr`；保持“TC 前不复用缓冲、超时中止、发 END 收尾”的语义 |
| 时间 | 64 位单调微秒（DWT 或通用定时器）+ ms tick（或软件计数）；保证 `Agent_Process` 6 s 过期；不要用非单调 RTC 做超时 |
| 锁/屏障/中断优先级 | `Agent_PortLock/Unlock` 用芯片等价短临界区；ISR 调 RTOS API 的规则按目标 RTOS/芯片；Cortex-M 注意 `BASEPRI` 优先级；其他核用等价屏蔽/原子 |
| 内存/身份 | 按目标链接布局重写 `Agent_PortMemoryAllowed`、`Read/Write`（对齐/字节序）、`Agent_PortIdentity`；**主机侧白名单、架构/端序/位宽默认值也要同步**（`workbench.py`、`serial_device.py`、`remote.py`）；UART 本身不解决 `EM_ARM` 默认值问题（见 README §0.5、aurix.txt） |
| RTOS 任务/队列 | 用目标 RTOS 的等价固定槽队列/信号量/通知；裸机按 §1.4；无 RTOS 时不要伪造 `FromISR` API；静态分配优先 |
| 调试/日志 | 目标工具链的 DWARF/日志扫描与 `LOG()` 绑定（`rt1064.txt` 仅 RT1064）；UART 默认 LOG 关，别把 USB 日志目录借给 UART 构建 |
| 物理层/连接器 | 3.3 V TTL、共地、TX/RX 交叉；隔离 DTR/RTS→复位；转接器支持目标 baud；香橙派板载 UART 注意控制台/引脚复用/设备树；不稳定 COM 号不要当身份（用稳定路径/序列号） |
| 不做的事 | 不复制 RT1064 地址窗口/波特率/任务参数到别的芯片；不用 USB 的 1 kHz/图像成绩；不修改通用 `agent.c` 来塞 UART 命令；不调用 `wake_cdc_port` |

**裸机/其他 RTOS 的最小验收**与 RT1064 相同（§5）；先回环/单变量/115200，再逐档提速；未实测前不宣称 1.5M/3M。

---

## 4. 低速预算、变量数/采样率建议（全部为估算，需实测）

### 4.1 计算口径

- 8N1 每字节 10 bit：理论线上限 `baud / 10` B/s：115200→11,520；921600→92,160；1,500,000→150,000；3,000,000→300,000 B/s。**这些不是应用可用吞吐**。
- 应用预算取 **70%**：`B_app = floor(0.70 × baud / 10)`（115200→8,064；921600→64,512；1.5M→105,000；3M→210,000 B/s）。剩余 30% 留给 ACK/控制/READ/PING/STATS/突发/重试和未计开销。
- **默认准入用最坏全转义值**：`wire_worst = 2 × link_raw + 1`。典型无转义 `wire_typ = link_raw + 1` 仅作乐观参考，**不能作为超预算默认准入**；实测得到低转义率并通过 60 s/10 min 后可切 measured 档并保留余量。
- 单组 N 个 4 B 变量（N≤32）：v2 payload `P = 17 + 4N`；COBS 帧 `P_link = 25 + 4N`（N≤32 时 raw_v2=23+4N<254，无额外 COBS 块）；link raw = `35 + 4N`；典型 wire = `36 + 4N`；**最坏 wire = `71 + 8N`**。多组分别求和；同变量多消费者合并到最快周期。混合宽度按 `P = 17 + Σwidth` 重新算；1/2/4 B 宽度都可能。
- 周期为 v2 `GROUP_SET` 的 u16 整数毫秒；`CAPS.min_period` 仍为 1 ms（现有固件固定），但 1 ms 只是协议下限，**不是** UART 能力承诺。有效周期 = `max(1 ms, 由预算算出的整数周期)`。默认准入建议从表中“建议起始周期”开始，实测后再放宽；不要静默把用户周期改短。
- 所有表**不含** LOG、图像、PERSIST、PING/STATS 等业务；控制开销约占小头但必须留在 30% 余量里。3M/1.5M 的适配器/时钟/线束支持性必须实测，不能因主机能设 baud 就认为可用。

### 4.2 单组 GROUP_SAMPLE 帧大小（4 B 变量）

| N（4 B 槽数） | v2 payload | COBS 帧（含尾 0） | link raw | 典型 wire（无转义） | 最坏 wire（全转义） |
| ---: | ---: | ---: | ---: | ---: | ---: |
| 1 | 21 | 29 | 39 | 40 | 79 |
| 4 | 33 | 41 | 51 | 52 | 103 |
| 8 | 49 | 57 | 67 | 68 | 135 |
| 16 | 81 | 89 | 99 | 100 | 199 |
| 32 | 145 | 153 | 163 | 164 | 327 |

单帧在线时间（典型/最坏，ms，仅发送该帧；不含控制/间隔）：

| N | 115200 typ/worst | 921600 typ/worst | 1.5M typ/worst | 3M typ/worst |
| ---: | ---: | ---: | ---: | ---: |
| 4 | 0.45 / 0.89 | 0.06 / 0.11 | 0.03 / 0.07 | 0.02 / 0.03 |
| 8 | 0.59 / 1.17 | 0.07 / 0.15 | 0.05 / 0.09 | 0.02 / 0.05 |
| 16 | 0.87 / 1.73 | 0.11 / 0.22 | 0.07 / 0.13 | 0.03 / 0.07 |
| 32 | 1.42 / 2.84 | 0.18 / 0.35 | 0.11 / 0.22 | 0.05 / 0.11 |

### 4.3 最坏全转义准入：70% 预算下的组率上限 / 建议起始周期（4 B 变量，单组）

下表中每格为 `预算上限 Hz / 建议起始周期`（周期向上取整到整数 ms，且不低于 1 ms）。**默认准入以此表为准**；实际配置建议再留一点余量（例如 32 路 115200 用 50 ms 而不是 41 ms）。不带 1 M/2 M 列；公式可套用任意 baud。

| 变量数（最坏 wire B） | 115200 | 921600 | 1,500,000 | 3,000,000 |
| --- | ---: | ---: | ---: | ---: |
| 4（103 B） | 78 Hz / 13 ms | 626 Hz / 2 ms | 1000 Hz¹ / 1 ms | 1000 Hz¹ / 1 ms |
| 8（135 B） | 59 Hz / 17 ms | 477 Hz / 3 ms | 777 Hz / 2 ms | 1000 Hz¹ / 1 ms |
| 16（199 B） | 40 Hz / 25 ms | 324 Hz / 4 ms | 527 Hz / 2 ms | 1000 Hz¹ / 1 ms |
| 32（327 B） | 24 Hz / 41 ms | 197 Hz / 6 ms | 321 Hz / 4 ms | 642 Hz / 2 ms |

¹ 预算上限超过 1000 Hz，被 `CAPS.min_period = 1 ms` 截为 1000 Hz；这不代表 1 ms 在真实 UART/主机上已实测通过。1 M → 32 路 214 Hz / 5 ms、2 M → 32 路 428 Hz / 3 ms（仅参考，不在本轮主档）。

**典型无转义上限（仅实测后参考，不可用于默认准入）：** 32 路时 115200≈49 Hz/21 ms、921600≈393 Hz/3 ms、1.5M≈640 Hz/2 ms、3M≈1280 Hz/1 ms（1000 Hz 截断）；8 路时 115200≈118 Hz/9 ms、921600≈948 Hz/2 ms、1.5M/3M≈1000 Hz/1 ms。若实测转义率低且 60 s/10 min 通过，可在 link profile 记录 measured 转义率/余量后再放宽准入；**没有实测数据前，按最坏值**。

### 4.4 建议档位与能力门控（低速 → 高速）

| 档位 | 建议支持（估算，需实测） | 默认关闭/不宣称 | 备注 |
| --- | --- | --- | --- |
| **115200（默认/低速）** | 基础 Watch/READ：1–4 路约 13 ms、8 路约 17 ms、16 路约 25 ms、32 路约 41–50 ms 周期（最坏准入）；短录（建议 ≤30 s 基线，有界）；RAM WRITE+ACK+读回；PING/STATS/CAPS；可选极少 LOG | **image、高率 VOFA、自动/长录、LOG 洪泛、PERSIST** 默认关；LOG 默认关 | 排障/调参档；32 路默认建议 50 ms 起；控制 30% 余量不可挤占 |
| **921600** | 4 路 2 ms、8 路 3 ms、16 路 4 ms、32 路 6 ms（最坏准入）；基础 Watch/READ/短录/RAM 写；高率 VOFA 仅在预算实测允许时 | image、自动/长录、LOG 洪泛默认关；PERSIST 默认关；`vofa_high_rate` 仅 `>=921600` 的咨询标志，不是保证 | 典型可到 32 路约 3 ms，但须实测后放宽；转接器需支持 921600 |
| **1500000** | 4/8 路 1 ms、16 路 2 ms、32 路 4 ms（最坏准入）；典型 32 路约 2 ms（实测后才用）；基础功能同上 | image、自动/长录、LOG 洪泛默认关；PERSIST 默认关；高率 VOFA 仍需预算 | 1.5 M 依赖适配器/时钟/线束；pyserial 参数可设 ≠ 硬件可靠 |
| **3000000** | 8/16 路 1 ms、32 路 2 ms（最坏准入）；32 路 1 ms 仅典型乐观值，必须实测后启用；基础功能同上 | image、自动/长录、LOG 洪泛默认关；PERSIST 默认关；高率 VOFA 仍需预算 | 3 M 对时钟误差/转接器/CPU 要求最高；未实测前不得写“支持 32 路 1 kHz” |

**能力行为口径（与主机 `uart_transport_caps()` 对齐；它是 advisory，未接线）：**
- **基线恒开**：`watch`、`read_value`、`short_record`、`write_ack`（都在预算内时；超预算先拒绝新需求/只读控制，不能先接受再丢）。
- **image**：本轮恒 `false`；即使 link 512 能装 489 B、即使 baud=3 M，也不宣称。主机 `uart_transport_caps(opt_in=("image",))` 抛 `ValueError`；MCU `AGENT_ENABLE_IMAGE=0`、CAPS bit4=0。
- **vofa_high_rate**：仅 `baud >= 921600` 的咨询默认开（`VOFA_HIGH_RATE_MIN_BAUD=921600`）；**未实测**；115200 默认关；真实启用还要看预算/实测。VOFA 只是主机把已有样本转 UDP，不额外占 UART；但高率 VOFA 会把更多变量拉进采样需求，按新增 demand 计预算。
- **long_record**：默认关，仅显式 opt-in；低速率（115200）不提供；无补发/无保证无缺口。短录保留，建议 ≤30 s 基线，有界、按实收样本落盘，gap 可见。
- **log_flood / LOG**：默认关；`log_flood` 仅显式 opt-in；UART 构建默认 `AGENT_ENABLE_LOG=0`；启用 LOG 必须按 §4.6 限速并纳入总预算。`log` 是否开启由后续实现/波特率/实测决定；本轮不宣称。
- **PERSIST**：UART 基线不提供；默认 `AGENT_ENABLE_PARAM_FLASH=0`。若未来启用，必须显式操作、CAPS_EXT bit2、ACK status 0 才算保存成功；超时不自动重发，先 READ 回读并显示“未确认”；Flash 擦写期间暂停大 LOG/高率采样/图像（本轮 image 无）。`WRITE`（RAM）始终带 v2 ACK，写后 READ 回读；ACK 丢失时不得自动重写，先读回判断。
- **超预算/过载处理**：默认拒绝新需求或提示可行组合，不静默改周期；只有显式配置/用户确认才降级；实际运行出现持续 gap/`rx_overflows`/`timeouts` 时降档并显示原因；`uart_transport_caps`/`transport_caps` 只是建议，不是实测能力。

### 4.5 `115200` 低速默认建议（典型“保留/关闭”清单）

- **保留**：基础 Watch（建议默认 ≤8 路、20–50 ms；32 路仅 41–50 ms）；READ；RAM WRITE+ACK+读回；PING/ACK；CAPS/CAPS_EXT；短录（有界，建议 ≤30 s）；STATS（低频）。可选极少 LOG（默认关；若开按 §4.6，115200 建议 ≤1 条/s 最坏）。
- **关闭/不承诺**：图像（恒关）；高率 VOFA（115200 关）；自动/长录（默认关）；LOG 洪泛（默认关）；PERSIST（默认关）。
- **不要**在 115200 上配置 32 路 × 20 ms（50 Hz，典型 164 B×50=8,200 B/s 已近 71% 线速，最坏 16,350 B/s 超线速）；典型仅供参考，默认 32 路用 41–50 ms。

### 4.6 LOG 限速（若未来开启；默认关）

`LOG_EVENT` 最大 payload=211 B，COBS 219 B；最坏 SLIP 459 B/条。LOG_SET 36 条/片约 989–991 B 最坏（主机发往 MCU 的一次控制帧；@115200 约 86 ms 线时间，仍在 v2 0.75 s 命令超时内；MCU 的 ACK 属控制帧，优先于遥测发送）。建议 LOG 总量（含 alarm）≤ **5% 线路预算**，且采样/控制总占用仍 ≤70%：

| baud | 5% 预算（B/s） | 最坏 459 B/条 → 条/s | 建议默认上限（最坏全转义） |
| ---: | ---: | ---: | ---: |
| 115200 | 576 | 1.25 | ≤1 条/s |
| 921600 | 4,608 | 10.0 | ≤10 条/s |
| 1,500,000 | 7,500 | 16.3 | ≤16 条/s |
| 3,000,000 | 15,000 | 32.7 | ≤32 条/s |

- 以上按最坏 459 B/条；典型 230 B 可到约 2×，但不得用于默认准入。alarm 可越过 ordinary，但同样计入预算；**控制/ACK 优先**。
- `AGENT_LOG_FROM_ISR=0` 为默认；若开 ISR 日志，必须满足 §3.3 优先级/上下文规则，并单独抖动测试。UART 默认 `AGENT_ENABLE_LOG=0` 时，CAPS_EXT bit1=0，主机不应订阅 LOG；若开启，先做日志专项验收，不能把“能发 LOG”当默认能力。
- 主机 `configure_logs` 36 条/片在 512 下合法（484/485 B）；LOG_SET 的分片/多帧仍是 v2 层，不占持续预算。若把 link `max_payload` 降回 480，必须把主机分片降到 ≤35 条/片（35 条 463 B→471/472 B），否则 `UartFrameTooLarge`。
- `log_flood` 默认 false；显式 opt-in 也只能在预算内，队列满会丢并体现在 `LOG_STATS.queue_drops` 与主机日志缺口；不能阻塞采样/控制。

### 4.7 图像在 UART 上不可行的估算（本轮 `AGENT_ENABLE_IMAGE=0`）

- 188×120 GRAY8 = 22,560 B；每片最多 452 B 像素（`IMAGE_CHUNK` payload 480 B），共 **50 片**（49 满片 + 1 片 412 B）。
- 每帧线上字节（SLIP 典型，含 link 头/CRC/END）：49×500 + 460 = **24,960 B/帧**；最坏全转义：49×999 + 919 = **49,870 B/帧**。
- 30 FPS 典型需 **748,800 B/s ≈ 7.49 Mbaud 8N1**，已超过 3 Mbaud 线速 300,000 B/s；即使 3 M 只跑图像、70% 预算，典型上限约 **8.4 FPS**（最坏约 4.2 FPS），且无余量给控制/采样；115200 典型仅 **0.32 FPS**。
- 因此：**512 B 能装下单帧（489 B）不等于 UART 可跑图像**；本轮 UART image 恒 false、`AGENT_ENABLE_IMAGE=0`，不提供 `IMAGE_CTRL/IMAGE_CHUNK`；若未来要评估，须先提高链路/实测（或走 USB/SPI），且不得用 USB 的 30 FPS 结果。

### 4.8 缓冲/延迟校验（估算）

| baud | 1 B 时间 | 最坏 SLIP 帧 1045 B 时间 | 4096 B RX 环可吸收连续字节时间 | 说明 |
| ---: | ---: | ---: | ---: | --- |
| 115200 | 86.8 µs | 90.7 ms | 355.6 ms | 长不过实际最大帧 991 B（LOG_SET）约 86 ms；环充裕 |
| 921600 | 10.85 µs | 11.3 ms | 44.4 ms | 需服务任务及时排空 |
| 1,500,000 | 6.67 µs | 7.0 ms | 27.3 ms | 建议事件/DMA；轮询 ≤1 ms |
| 3,000,000 | 3.33 µs | 3.5 ms | 13.7 ms | 建议 DMA/中断 + 高优先级 RX 服务；2048 B 环仅 6.8 ms，不够宽裕 |

- 实际非图像最大帧是 LOG_SET 36 条（最坏 991 B）和 LOG_EVENT（459 B）；采样帧最多 327 B 最坏。若 LOG 关闭，常见最大为 327 B；但环/缓冲仍按 link 最坏边界设计。
- TX 超时公式对最长非图像帧（991 B）：115200 → 86+50=136 ms；921600 → 11+50=61→最低 100 ms；1.5M/3M → 最低 100 ms；均小于主机 v2 命令超时 0.75 s 与 `send_timeout` 1.0 s。若未来调高 link/帧长，重新计算。
- 单帧发送期间无法插入 ACK：在 115200 发送 327 B 最坏采样帧约 2.84 ms；991 B LOG_SET 约 86 ms；ACK 可能排在其后。控制优先 + 预算内限幅可保证 P99 目标（§5.6）。若允许 PERSIST/Flash 擦写（默认关），在 RX 服务任务里阻塞可能超过 4096 B 环在 1.5M/3M 下的吸收时间；启用前必须评估并暂停其他 RX 需求。

---

## 5. 测试与验收

### 5.1 已有与缺口

- **主机侧**：`uart_transport.py` 原型已有 fake serial 测试（`tests/test_uart_transport.py`；以实际文件/命令为准）；不接真实串口、不接 Workbench、不解析 v2/COBS。可提供帧/CRC/SLIP/队列/超时/异常测试，但不能证明 MCU 或真机。本轮（2026-12-16）在本地用仓库附带 Python 运行 `python -m unittest tests.test_uart_transport -q`：**43 项通过（exit 0）**；仍仅为主机 fake serial 证据。
- **MCU 侧**：尚无 `agent_uart_wire`/UART 端口代码、无 C 向量测试、无回环、无上板；**以下全部是待执行验收用例**。
- 2026-12-16 18:38 f475 已受控烧录并绑定 `43d6…`；新 build 冷复位/LOG/5 s+90 s 录制见 `f475-postflash` 报告（`_local/audit/f475-postflash-validation.md`，19:14 定稿：两次 nRESET 后 Flash 恢复 123456/默认 2、LOG 16 条、5 s/90 s 录制 0 drop/0 gap 通过；最终验收以 lead 汇总为准），但新 build 真机 32 路 1 kHz、断电恢复、10 分钟以上长录、压力等仍未验收（旧 build `a7f996…` 时代有 10 分钟 2 变量长录与 RAM+Flash 写/保存，冷复位恢复未证明）；这些历史结果与 UART 无关，不能引用为 UART 通过。

### 5.2 编解码/链路层单测（C、Python 同一组向量）

| ID | 用例 | 期望 |
| --- | --- | --- |
| U1 | CRC `"123456789"`；若干已知 raw 帧 | `0x29B1`；MCU 与 Python 一致 |
| U2 | 黄金向量 A（HELLO） | 逐字节一致；解码 payload 再经 `CobsDecoder`→`parse_frame` 得 v2 HELLO；`UartTransport.write/read` 往返等值 |
| U3 | 黄金向量 B（WRITE 含 00/C0/DB） | 转义位置、长度、CRC、payload 完全一致；SLIP 解码后 payload 等于原 COBS 帧（含尾 0） |
| U4 | 长度边界：payload 0/1/247/248/480/512，均 0xFF；513 超限 | 最大 raw 522、最大 SLIP 1045；合法帧往返；513 编码抛 `UartFrameTooLarge`/MCU 入队拒绝 |
| U5 | 任意分片：1 B、2 B、3 B、7 B、粘包多帧、前后/帧间多个 END、空帧 | 每帧仅 END 后产出；空帧忽略；无丢失/无重复；解析器可跨 `feed` 保持状态 |
| U6 | 错误输入：坏 magic、坏 version、长度过短/不匹配、声明 len>512、CRC 翻转（header/payload/CRC）、非法 ESC、ESC 后 END、丢弃 END 的截断帧 | 整帧丢弃且不派发；对应计数 +1；在下一个 END 后恢复并正确接收后续合法帧 |
| U7 | 头部提前拒绝：声明 len=513 后跟大量数据 | 收到 8 B 头后进入 discard，不无界增长；不分配/不写越界；下一个 END 恢复 |
| U8 | `frame_type` 非 0；payload_len=0 | 丢弃并计 `bad_type`/`bad_length`；不进入 `Agent_RxBytes` |
| U9 | CRC 覆盖范围验证 | 改变转义/END 不改变 CRC 计算；CRC 低字节在前；覆盖含所有 header 字节与 payload |

### 5.3 v2 端到端回环（主机 fake/串口 ↔ MCU 端口）

- **最小链路**：主机 `UartTransport` + `CobsDecoder`/v2 会话（真实集成前用脚本驱动）↔ 目标 MCU（或先 C 侧 host harness 模拟 `Agent_Port*`）：
  1. HELLO → ACK(0) + CAPS(34 B)；解析 build_id/boot/slots=32/min period=1/max payload=480/flags：image bit=0。
  2. CAPS_EXT → STATS bit；若 LOG=0 则 bit1=0；PERSIST 默认 bit2=0。
  3. PING → ACK；持续 2 s 心跳。
  4. READ 1/2/4 B 变量；WRITE 1/2/4 B → ACK(0) → 独立 READ 回读一致；越界/对齐/长度错误返回预期 ACK 状态，且不改内存。
  5. GROUP_SET（1/4/8/16/32 路，周期按 §4.3）→ ACK；GROUP_SAMPLE：generation/sequence/µs/值与 GROUP_SET 顺序一致；GROUP_CLEAR 生效；失败 GROUP_SET 保留旧组。
  6. STATS：11 个 u32 可解析；`rx_overflows`/`timeouts`/`dropped` 注入后按预期增加；`missed_sample_ticks`/`max_interval_us` 有合理值。
  7. 可选（LOG 开启专项）：LOG_SET 36 条/片 → ACK；LOG_EVENT 文本/数字、截断位、alarm 次序；LOG_STATS；LOG_SET 跨片 offset 生效；无订阅不格式化。
  8. 图像：不发送 `IMAGE_CTRL`/不产生 `IMAGE_CHUNK`；主机根据 CAPS bit4=0 不显示/不启用。
- 校验链路 payload 的尾 `0x00` 保留（WRITE/GROUP_SET 等含零字节）和 `CobsDecoder` 无额外缓冲假设。

### 5.4 坏 CRC、掉字节、噪声与重同步（不得产生副作用）

| 注入 | 期望 |
| --- | --- |
| 翻转 header/payload/CRC 任一位（多次、各位置） | 接收侧 `bad_crc`/`bad_header`/`bad_length` 对应 +1；v2 无 ACK/无写；下一合法帧恢复 |
| 删除/插入/重复 1 个字节（含中间、含 END 前后） | 残帧丢弃；若 END 还在，可能在 END 处计 `bad_crc/bad_length`；后续合法帧恢复；不得把后半帧误当 v2 帧 |
| 注入噪声 `0x00/0xC0/0xDB/0xFF` 到帧间或帧内 | 帧内噪声→CRC 失败；`0xC0` 会提前结束该帧；丢弃后下一个 END 恢复；不崩溃/不越界 |
| 连续坏帧 1000 次 + 最终合法 PING | 计数准确；最终 PING 得到 ACK；期间无 WRITE/PERSIST 执行（用可观察 RAM/Flash 检查） |
| 坏 CRC 的 WRITE / PERSIST 帧 | 目标 RAM/Flash 字节不变；无 ACK；随后合法 READ 仍正确 |
| 截断帧（缺 END）后直接下一帧 | 两帧被当作一个坏帧丢弃（直到下一帧 END），再下一帧恢复；解析缓冲不越界、不长时间卡死 |
| 主机端 `UartTransport` 同等注入 | `state()["errors"]` 各计数符合；`read()` 不返回坏 frame；上层 CobsDecoder 不看到坏 payload |

**验收要求：** 坏帧 100% 不进入 v2 派发；`WRITE`/`PERSIST` 的 RAM/Flash 副作用在坏 CRC 注入下为 0；重同步后无状态泄漏（会话/组保持）。建议加入随机帧 fuzz（短/长/随机分片），至少 10 万次字节流不变式。

### 5.5 掉线、重连、超时、背压

| 场景 | 期望 |
| --- | --- |
| 主机 close/open（同实例/新实例）；序列重置/从任意 seq 开始 | 主机 decoder/RX 队列重置、计数保留；MCU 接受任意 link seq；HELLO 成功后新会话；旧 pending 失败；不把旧样本混入新 generation |
| MCU 复位/掉电重启 | 新 boot token；host 识别并重握手；旧组/LOG 需求清零；build ID 相同仍须重读 CAPS；不误用旧会话 |
| 拔插 USB-TTL/线 | 主机读错误/EOF→离线；重开后重握手；MCU 侧残帧被丢弃/超时；不发生自动写重放 |
| 主机不消费 `read()`（RX 队列满） | reader 仍持续收帧；`rx_queue_size=256` 满后丢最旧并 `rx_dropped++`；上层见 sample/LOG gap；MCU 无感知（无限流） |
| 主机串口读取线程停止/OS 缓冲满导致主机写阻塞 | 主机 `write()` 达到 `send_timeout` 抛 `UartSendTimeout`/`backpressure_timeouts`；上层 close/重连；MCU 无流控仍按预算发送，队列/TX 超时在本地计数；不得死锁采样/控制 |
| MCU RX 环溢出（突发 >4096 B 或停服务） | `rx_overflows++`、epoch++、丢弃至 END、`CheckLink` false→`Agent_Init`；主机看到超时/坏帧；HELLO 后恢复；计数器只计一次 |
| 主机 `write_timeout`/掉字节 | `UartSendTimeout`/`UartWriteError` 按原型语义；不自动重发 WRITE/PERSIST；重连后先读回/核对 |
| 主机 `read()` 超时 | 返回 None（非错误）；`UartReadError` 只在读线程故障；`close()` 后未消费帧仍可读/随后 `UartClosedError` 按原型 |
| MCU 6 s 无有效命令；host PING 2 s | 主机命令超时/判离线；MCU 过期清会话，下个非 HELLO 命令 ACK VERSION；HELLO 重建 |
| 主机 `write` 显式大 sequence/回绕 | 链路 seq 回绕不触发 MCU 错误/去重；v2 seq 匹配仍正确 |
| 20 次重连循环 | 无 fd/任务/队列泄漏、无陈旧回调；计数单调；每次可重新 Watch/短录/写读 |

### 5.6 吞吐、延迟、长稳（真机必须做；目前未做）

**测试矩阵（建议）：**

1. **回环/仿真**：先 PC 侧 C codec + 假串口（`UartTransport(serial_instance=fake)`）跑 U1–U8；再用真实 USB-TTL 把 MCU TX↔RX 回环（先单变量），最后接主机。
2. **波特率**：115200 → 921600 → 1,500,000 → 3,000,000 逐档；每档先 1 路、8 路、16 路、32 路（4 B 变量），按 §4.3 的“建议起始周期”及更宽一档；混合 1/2/4 B 宽度另测。
3. **持续**：每档每配置 **60 s**；选定档/目标配置 **10 min**（最好 30 min）连续采样+心跳+周期 READ/WRITE；记录：
   - 实际 `baud`/适配器型号/端口稳定路径、线缆、共地、DTR/RTS 接线；
   - 线上字节数、SLIP 转义率、`sample_gaps`、`gateway_drops`、主机 `rx_dropped`、MCU `rx_overflows`、`timeouts`、`link_resets`、`bad_crc` 等；
   - P50/P95/P99 控制延迟（PING/READ/短 WRITE→ACK），最大延迟；
   - MCU CPU/任务栈 high-water/ISR 频率/峰值队列/`dropped[]`/`peak_bytes[]`；
   - 重连、坏帧注入后的恢复时间；主机/从机日志与抓包证据。
4. **降档验证**：测出某档不稳时，降周期/减变量/降 baud 后重跑 60 s；记录为什么降、哪个计数器触发。1.5M/3M 若转接器/板子不支持，记录“不支持/未验证”，不得用 921600 结果替代。
5. **USB 回归**：每次 UART/构建/端口改动后跑现有 USB 路径测试/握手/采样/写读/LOG/掉线；确认 USB 帧、唤醒、511 B/10 ms 等未改变；默认构建仍是 USB。

**建议验收门限（规划值，不是实测结果；需 lead/需求确认后固定）：**
- 目标档位 60 s：`rx_overflows=0`、`timeouts=0`、`link_resets=0`、`bad_crc=0`（干净线）、`sample_gaps=0`；主机 `rx_dropped=0`、`send_timeouts=0`、`backpressure_timeouts=0`；若任一项非 0，则该档不通过，降档后重测。
- 控制延迟：目标档位下 P99 PING/READ/短 WRITE ACK ≤300 ms @115200，≤100 ms @≥921600；任何 v2 命令不得达到 0.75 s 超时（或按最终集成超时定义）；控制/ACK 不因遥测积压而丢失。
- 长时间：10 min 内无增长性队列积压/内存泄漏/任务栈余量低于安全值；无 rx overflow/timeout；实际线上占用不超过最坏预算 70%（或记录实测 profile 并留 ≥20–30% 余量）。
- 错误安全：坏 CRC/坏帧注入下 WRITE/PERSIST 副作用为 0（100%）；坏帧计数与注入一致；重同步后恢复；20/20 重连成功。
- 图像：UART 全程不出现 IMAGE_CHUNK；主机不宣称 image；没有依赖 `wake_cdc_port`/DTR/RTS 的调用（测试 fake/monkeypatch 断言未被调用、未设置 dtr/rts）。
- 文档：测试记录必须注明“仿真/回环/真机”、固件 build ID、AXF SHA、索引 digest、适配器型号、线材/端口、日期、命令；未跑的项写“未验证”。

### 5.7 明确未实现/未验证

- **MCU 侧**：`agent_uart_wire.c/.h`、`E18/code/port/rt1064_uart/agent_port.c/.h`、`app_uart.*` 尚未创建；无 `Agent_UART_*` 实现；无 UART 构建；无 C 单测/回环/上板；无 DMA/缓存/ISR 优先级验证；无 921600/1.5M/3M 真机实测。
- **主机侧**：`uart_transport.py` 只是独立原型，**未接 Workbench/device service/`transport_caps`/HTTP**；未在真实串口或 E18 上验证；`serial_device.py` UART 分支（不调用 `wake_cdc_port`、`configure_logs` 兼容、异常映射、能力门控）尚未实现；主机 `uart_transport_caps()` 是 advisory，未接 UI/MCP。
- **能力/功能**：UART image 未支持（本轮关闭）；LOG/PERSIST 未验证；高率 VOFA/长录/LOG 洪泛未验证；`transport_caps`/DemandPlan/UI 门控未接线；SPI 未验证（另见 SPI 文档）。
- **平台**：AURIX/其他芯片无 UART 端口/工具链/板级验证；香橙派板载 UART、USB-TTL 转接器、DTR/RTS 复位行为、1.5M/3M 档未验证；`wake_cdc_port` 禁用尚未在真实 `serial_device.py` 路径上落地（当前 `_open` 仍无条件调用）。
- **数值**：本文全部 baud/周期/变量数/帧大小/延迟是估算或理论值；除已注明的 COBS/帧大小实测（主机侧）外，**没有 UART 真机吞吐数据**；不得把 §4 表格写成“已支持/已通过”。

### 5.8 建议落地顺序（本轮未实施）

1. **先把纯链路层做对**：新增 `agent_uart_wire.c/.h`，在 PC 上以 §2.7 向量/C 单测对齐 Python；跑 CRC/SLIP/边界/坏帧/分片/fuzz。此步不依赖 RT1064 或 RTOS。
2. **RT1064 独立回环**：选口/引脚，按 §3.2 建 UART 构建；先不接 v2，只发收 link 帧（115200，8N1），确认 TX 完成/超时、RX 环/溢出/重同步、D-Cache 与 ISR 行为。验证通过后才接 `Agent_PortSubmit`/`Agent_RxBytes`。
3. **最小 v2 业务**：HELLO→CAPS→CAPS_EXT→PING→READ→WRITE+回读；再接 GROUP_SET/SAMPLE/CLEAR 与 1–4 路；短录由主机后续接入。此步用 fake serial 与真实 USB-TTL 各跑一遍。
4. **预算与降档**：115200 按 §4.3 最坏准入测 8/16/32 路 60 s；通过后再测 921600；1.5M/3M 只在转接器/时钟/线束确认支持时验证；LOG/PERSIST 各自专项，image 不进入 UART 验收项。
5. **收口文档/状态**：只有完成（2）–（4）并有证据后，才把 `porting/README.md`、`protocol/agent-v2.txt` 等从“未实现/原型”改为“已实现/已验证（列明档位）”；本轮交付保持设计/原型状态。

---

## 6. 与主机原型/其他文档的接口对齐

### 6.1 主机 `gateway/smartcar_debug/uart_transport.py`（原型，已落盘）

| 项 | 原型事实（以源码为准） | MCU 侧配合 |
| --- | --- | --- |
| 类/构造 | `UartTransport(port, baud=115200, *, serial_factory=None, serial_instance=None, max_payload=512, rx_queue_size=256, tx_queue_size=8, poll_timeout=0.05, write_timeout=0.2, send_timeout=1.0, initial_sequence=0)` | MCU 固定 8N1/baud；`max_payload` 512 对齐 |
| 方法 | `open() -> self`；`close()`；`read(timeout=None) -> UartFrame|None`；`write(payload, *, frame_type=0, sequence=None, timeout=None) -> UartFrame`；`state() -> dict` | `write` 的 payload 原样放进 link；`read` 返回 payload 原样给上层 CobsDecoder |
| 帧类型 | `UartFrame(sequence, payload, frame_type)`；payload 不透明；默认 type=0 | MCU 只接受 type 0；集成调用不传非 0 |
| 超限 | `write()` 在等待/编码前抛 `UartFrameTooLarge`（`UartFrameError(ValueError)` 子类）；`state()["max_payload"]` | MCU `Agent_PortSubmit` 拒绝 >512/空；接收 `too_large`/`bad_length`；不截断 |
| 错误/计数 | `UartSendTimeout`（`sent,total`）、`UartClosedError`、`UartReadError`、`UartWriteError`；`state()["errors"]` 含 `bad_crc/bad_length/bad_header/bad_escape/too_large/rx_dropped/send_timeouts/backpressure_timeouts/write_errors/read_errors/...`；RX 满丢最旧计 `rx_dropped`；TX 满 8 写者/超时 | MCU 本地 `Agent_UART_LinkStats` 同名错误分类；`Agent_PortStats` 映射见 §3.7；两边分别统计 |
| 链路 seq | 自动递增（0..65535），显式 seq 不推进计数；新实例从 `initial_sequence` 开始；同一实例重开不重置（按原型实现）；仅观测 | MCU 不依赖对端 seq 连续性/起始值；不去重 |
| 超时 | 上表；`write` 完成=后端接受全部 wire，不是 ACK；读线程错误→`UartReadError` | 与 MCU TX 完成/超时区分；v2 命令超时另设 |
| 不碰 DTR/RTS | 原型明确不访问控制线、不调用 `wake_cdc_port`、不 `reset_input_buffer`；默认 backend 只传 port/baud/timeout/write_timeout | MCU 不等待 DTR/RTS；主机适配器接入时同样不得调用 |
| 能力 | `uart_transport_caps(baud, opt_in=...)` 是 advisory、未接线：基线 `watch/read_value/short_record/write_ack`；`image` 恒 False，传 `opt_in=("image",)` 抛 ValueError；`vofa_high_rate` 仅 `baud>=921600` 默认开；`long_record`/`log_flood` 仅显式 opt-in；`VOFA_HIGH_RATE_MIN_BAUD=921600` | MCU 不把 advisory 当固件 CAPS；真实能力=固件 CAPS/CAPS_EXT ∩ 链路/实测/部署策略；`AGENT_ENABLE_IMAGE=0` 保证 image bit 0 |
| 测试/状态 | host 测试为 fake serial；未接 Workbench；不解析 v2/COBS | 需要新的 UART 会话适配器（未实现），不能直接把 `UartTransport` 当 `SerialTransport` 用 |

主机原型的通用帧测试允许任意 `frame_type`（`docs/UART传输原型.md` 的参考向量可能用非 0 值做不透明回环）；**这不等于 UART v2 profile 接受非 0**。接入 v2 时所有 `write(payload)` 调用必须使用默认 `frame_type=0`；MCU 侧对本轮 UART v2 只派发 type 0，其他 type 丢弃并计 `bad_type`。若未来要把 type 用于链路管理，需另立版本并同步 `protocol/agent-v2.txt`。

**主机接入时仍需做（未实现、不属本文件修改）：**
- 把现有 `SerialTransport` 的会话/请求匹配/组采样/LOG/图像解析抽成可复用层，UART 适配器在其下接入 `UartTransport`；USB 路径保持原行为；
- UART 打开分支**不调用** `wake_cdc_port`、不改 DTR/RTS；`_open` 现有代码第 77 行无条件调用必须先分支；
- 把 `UartFrame.payload` 交给 `CobsDecoder`→`parse_frame`；保留尾 `0x00`；
- 把 `UartFrameTooLarge/UartSendTimeout/UartClosedError/UartReadError/UartWriteError` 映射为会话层错误/重连策略；`state()["errors"]` 入设备状态；
- 能力门控：image 恒关；UART 默认 LOG/PERSIST 关；周期/变量数按 §4 最坏准入；高率 VOFA/长录/LOG 洪泛默认关；
- 主机构建/配置：`max_payload=512`；`serial_device.py` 的 `configure_logs` 36 条/片在 512 下合法（无需改）；如果误配 480 则需降到 35 条/片，或恢复 512；
- 检查 `SerialTransport`/`RemoteTransport` 的 `EM_ARM/little/32` 默认值、RAM 白名单与目标芯片匹配（与 UART 不是同一问题，但换芯片时必须一起改，见 README §0.5）。

### 6.2 与 `docs/传输回退与能力降级设计.md` 的关系

- 该文档（transport-fallback）负责主机侧能力/预算/降级/回退策略；本文件负责 **MCU 侧链路/端口/驱动/测试**。两者共识：SLIP+8B 链路头+CRC16/CCITT-FALSE、payload=COBS v2 含尾 0、`max_payload=512`、无链路 ACK/重传/`LINK_CAPS`/`LINK_SET`、image 默认关、用最坏全转义做默认准入、无 MCU UART 端口/未实测。
- 若其文档中仍残留 `480`/“35 条/片”或旧的 `COBS(raw||crc)||0x00`/`LINK_CAPS` 作为“当前”口径，以 lead 仲裁 + 本文件 + 主机源码为准，并由 transport-fallback 更新；其文档中“未来替代建议”只能标为未实现，不得与当前原型混称。
- SPI 不属本文件；不把 SPI 槽/能力套到 UART。

### 6.3 与现有文档的冲突/待更新行（供 lead 收口）

**本文件不修改这些文件；以下行在实现/评审收口时需由对应负责人更新，避免“文档说已完成/仍是旧格式”。**

| 文件 | 当前行/原文（当前版本） | 建议改动 | 触发/备注 |
| --- | --- | --- | --- |
| `docs/porting/README.md` | L11 “当前正式支持 USB CDC；UART 的 CRC 和端口未完成，SPI 未实现” | 改为：“正式仍仅 USB CDC；UART 有主机原型 `uart_transport.py` 与 MCU 侧设计规格 `uart-mcu-port.md`（未实现/未上板，默认 115200、image 关闭）；SPI 未实现” | 现在可先加“设计规格”链接，但不得写已支持；实现/验收后再改状态 |
| 同上 | L33 “通用；UART CRC/SPI 块封装尚未加入” | 改为“通用；UART 链路原型（SLIP+CRC16，未实现/未上板）见 uart-mcu-port.md；SPI 块封装未实现”；或等协议文档落地后引用 | 与 protocol/agent-v2.txt 同步 |
| 同上 | L89 `wake_cdc_port` 行 | 补充“UART 原型不调用/wake；`serial_device.py::_open` L77 当前仍无条件调用，UART 接入前必须分支” | 已在 §2.11 说明 |
| 同上 | L181–196 §3（“当前正式数据通道只有 USB CDC”“UART 正式生产使用前还需要双方协商的 CRC16…”） | 更新为：UART link v1 已定为 SLIP+8B头+CRC16、无带内协商、无链路 ACK/重传、max_payload=512；但 MCU 端口/主机接入/实测均未完成，正式仍 USB；image 不开；引用本文件与 `uart-mcu-port.md` | 等 lead/协议评审；不能暗示已生产可用 |
| 同上 | L270 移植模板“传输”行 | 可补充“链路封装/CRC、max_payload、帧类型/seq、超时、发送完成、最坏 SLIP 预算”作为必填项 | 可选 |
| `protocol/agent-v2.txt` | L1–3 “USB does not add CRC. A UART port requires separately verified integrity support before use.” | 新增 UART 链路段或引用：SLIP+8B 头+CRC16/CCITT-FALSE、payload=COBS v2 含尾 0、max_payload=512、link seq 独立、无链路 ACK/重传、image 关；USB 不变；标注“原型/未实现”直到验证 | 协议唯一事实来源；需 lead 批准后改；不要让读者以为 v2 业务头变了 |
| 同上 | L47–53 LOG_SET 段 | 注明 UART 512 B 可容纳 36 条/片（484/485 B）；若某链路 `max_payload` 更低需降低每片条数；`LOG_EVENT` 上限 219 B 不变 | 与 §2.6 对齐 |
| `docs/下一阶段实施计划与香橙派部署审计.md`（**历史稿，顶部已标明**） | L20 “协商 CRC…”；L184 的 `COBS(raw||crc)||0x00` 建议；L185 的 LINK_CAPS/LINK_SET 协商；L186 的“丢到下个 0 边界”；L192–202 旧 155 B/组与旧预算表 | 在历史稿中加“后续变更/已被 lead 2026-12-16 仲裁替代”注记，指向本文件与 `uart_transport.py`；或保持历史不改但明确不得作为当前线格式依据。当前口径：SLIP+8B 头、max_payload 512、最坏 327 B/组（典型 164 B）、无协商命令、image 关 | 不要静默当作现行计划；lead 决定是否回填历史注记 |
| `docs/porting/aurix.txt` | L19–21 “现版 UART 生产用 CRC16 协商待实现” | 改为“UART 原型链路为 SLIP v1+CRC16，无带内协商；MCU/AURIX 端口、实测未完成；生产前仍需端口实现与板级验证” | AURIX 无 UART 代码/验证；不要照抄 RT1064 地址/时钟 |
| `docs/porting/rt1064.txt` | L7–27 参考映射；L45–48 USB StreamBuffer/任务/超时 | 在参考映射加“UART 回退：`uart-mcu-port.md`（设计，未实现）”；明确 L45–48 的 511 B/10 ms/16 KiB/图像任务是 **USB 专用**，不能套 UART | 当前 E18 仍只有 USB；实现 UART 后补新文件/验证记录 |
| `docs/README.md` | L96 “UART / SPI 等多接入通道：目前只有限制说明，没有可执行移植/测试步骤” | 改为“UART 有 MCU 侧设计规格（未实现）+ 主机原型；SPI 原型/设计另列；均未真机验收”并链接 | 文档地图状态 |
| `docs/validation.txt` | L39 “UART v2 CRC、跨 MCU 网关白名单配置…仍待完成” | 补充“UART 链路原型/设计规格已有，但 MCU 端口、主机接入、板级验证仍待完成”，不要标为已通过 | 历史验证记录；保留事实 |
| `HANDOFF.md` | 当前状态/传输说明（目前无 UART 行；需 lead 汇总时新增） | 增加一句“UART 回退仅为主机原型+MCU 设计规格（`uart-mcu-port.md`），未实现/未上板；正式仅 USB；不调用 wake_cdc_port”；待验证项列 §5.7 | 可选；按 HANDOFF 更新约定 |
| `docs/传输回退与能力降级设计.md`（transport-fallback 负责） | 2026-12-16 04:19 复核：已改为 512 口径（L16/L44/L46/L48/L196/L242 等）；如后续仍有 `480`/“35 条/片”残留，以 512 为准 | 无需再改；继续保持与本文 `max_payload=512`/最坏准入一致 | 不属本文件修改；已通知负责人 |
| `gateway/smartcar_debug/uart_transport.py` 模块 docstring/说明 | 2026-12-16 复核：已写 `max_payload=512`、`IMAGE_CHUNK 489` 与 LOG_SET 36 条 484/485 说明 | 保持同步；若再改常量/文档，以源码为准并通知本文件 | 属 uart-transport 文件；仅提醒，不代改 |
| `docs/UART传输原型.md`（已存在） | 2026-12-16 复核：已交叉引用 `uart-mcu-port.md`，写清 host 512、image 仍关、未接 Workbench、未真机验证；IMAGE_CHUNK 最坏已改为 **489 B**；`frame_type` 已注明通用链路测试可用非 0、UART v2 集成 profile 只用 `0`（与本文一致） | 无需再改；仅保持同步 | 负责人 uart-transport；已对齐 |

**结论口径：** 本文是**设计规格**，不是“已完成/已支持”。在 MCU 端口代码、主机 UART 会话接入、E18 回环/真机 60 s + 10 min 数据、坏帧/重连证据齐备前，所有对外状态必须保持“USB CDC 正式；UART 原型/设计、未验证”。

---

## 7. 参考与证据索引

- 主机原型：[gateway/smartcar_debug/uart_transport.py](../../gateway/smartcar_debug/uart_transport.py)（`DEFAULT_MAX_PAYLOAD=512`、`FRAME_HEADER_SIZE=8`、`SLIP_*`、`crc16_ccitt_false`、`UartTransport`、`uart_transport_caps`；原型未接 Workbench）。
- 主机原型说明：[docs/UART传输原型.md](../UART传输原型.md)（已存在；原型/未接 Workbench/未在 E18 验证；含参考向量与主机 API）。
- 现有主机会话：[serial_device.py](../../gateway/smartcar_debug/serial_device.py)（`_open` 的 `wake_cdc_port`、`configure_logs` 36 条/片、`command` 0.75 s、`_keepalive` 2 s）；[agent_protocol.py](../../gateway/smartcar_debug/agent_protocol.py)（COBS、v2 帧、`wake_cdc_port`）。
- v2 协议：[protocol/agent-v2.txt](../../protocol/agent-v2.txt)。
- MCU 通用/参考：[agent.h](../../E18/code/core/agent.h)、[agent.c](../../E18/code/core/agent.c)、[agent_port.c](../../E18/code/port/rt1064/agent_port.c)、[examples/baremetal/agent_loop.c](../../examples/baremetal/agent_loop.c)、[E18/user/src/main.c](../../E18/user/src/main.c)、[app_usb.c](../../E18/code/port/rt1064/app_usb.c)、[isr.c](../../E18/user/src/isr.c)、[FreeRTOSConfig.h](../../E18/user/inc/FreeRTOSConfig.h)、[zf_driver_uart.c](../../libraries/zf_driver/zf_driver_uart.c)。
- 移植/预算：[docs/porting/README.md](README.md)、[docs/porting/rt1064.txt](rt1064.txt)、[docs/porting/aurix.txt](aurix.txt)、[docs/传输回退与能力降级设计.md](../传输回退与能力降级设计.md)、docs/下一阶段实施计划与香橙派部署审计.md。
- 主机原型测试：[tests/test_uart_transport.py](../../tests/test_uart_transport.py)（已存在；fake serial，只覆盖主机链路，不代表 MCU/真机）。
