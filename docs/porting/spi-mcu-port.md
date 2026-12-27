> **历史原型**  本文记录早期 SPI 方案。1.3.0 的 SPI 实现每次片选交换一个 512 字节全双工槽，两种线格式不兼容。接入新硬件请按 [MCU 链路指南](mcu-links.md) 操作。

# SPI 回退：MCU 从机端口规格（E18 / RT1064 参考，配套主机 `spi_transport.py` 原型）

> 状态（2026-12-16）：**设计规格，不是已实现功能**。本文只新增本文件，不改源码、测试、
> E18 固件，不构建、不烧录、不提交 Git。仓库中**没有** SPI 的 MCU 端口、`AGENT_LINK`
> 选择宏或 `Agent_RT1064_SPI_Init`；文中这些名字是**建议接口**，不是既有代码。
>
> 配套主机原型已落盘：[`gateway/smartcar_debug/spi_transport.py`](../../gateway/smartcar_debug/spi_transport.py)
> 与 [`tests/test_spi_transport.py`](../../tests/test_spi_transport.py)，说明见
> [`docs/SPI传输原型.md`](../SPI传输原型.md)；本机离线运行
> `python -m unittest tests.test_spi_transport`：42 项通过 / 103 个 subTest（fake 后端，未接触真实
> SPI 硬件）。原型**未接入** `Workbench`、设备服务、TOML 或 CLI；SPI 当前仍属“硬件/overlay 存在
> 但未启用”。配套的传输回退/能力降级总设计见
> [`docs/传输回退与能力降级设计.md`](../传输回退与能力降级设计.md)。
>
> 线格式以 `spi_transport.py` 的实际代码为准；本文给 MCU 从机实现规格，并标出主机原型的
> 已实现/未实现边界。`docs/SPI传输原型.md` 与 `docs/传输回退与能力降级设计.md` 已引用本文件；
> 若三者出现出入，以 `spi_transport.py` 实际代码和本文件的槽格式/时序为准，两侧须同步修订。
>
> 所有时间、吞吐、档位数字都是**估算/待实测**；“70% 线时预算”是设计口径，不是代码强制。

---

## 0. 给实现者的最短路径

1. **角色**：OrangePi（Linux `spidev`）= SPI 主机；E18/RT1064 = SPI 从机。SPI mode 0
   （CPOL=0，CPHA=0）、8-bit、MSB-first、CS 低有效。
2. **一次槽交换默认是 split**：两次 512 B `xfer2`（两条 CS）——请求槽 → 主机等待
   `turnaround_gap_s`（默认 1 ms）→ 全零占位读出响应槽。从机在两条 CS 之间准备响应。
   `single`（一条 CS 连续 1024 B，同一 CS 内出响应）是可选应急模式，**必须硬件验证**；
   本文只把 split 作为 MCU 首版实现目标（`spi_transport.py:948-986`）。
3. **槽**：固定 512 B；12 B 头 = `"SP"`、version=1、type（1 请求 / 2 响应 / 3 续传）、
   flags（bit0=MORE，仅 RESPONSE）、reserved=0、seq u16、payload_len u16、CRC16 u16；
   CRC-16/CCITT-FALSE 覆盖 `slot[0:10] + payload`。payload 是**恰好一个去 COBS 的
   agent-v2 逻辑帧**（`<BBHH>` + ≤480 B，最长 486 B ≤ 500 B）；其余补 0，接收方忽略 padding。
4. **v1 命令子集**：主机原型已实现 `PING(15)`、`READ(13)→READ_VALUE(14)`、
   `WRITE(4)→ACK` 后立即 `READ` 读回；`xfer` 可发任意命令，但原型**不实现**自动
   `HELLO→ACK+CAPS`、`GROUP_SET/GROUP_SAMPLE`、`STATS` 集成、LOG、PERSIST、图像、VOFA。
   主机原型文档明确：**当前 `xfer(CMD_HELLO)` 不是原串口握手语义，不要把它当正式握手**
   （`docs/SPI传输原型.md` §6.3）。现有 `agent.c` 又要求 HELLO 才激活会话，因此“原型直连
   现有固件”存在会话引导缺口；§4.9 给出需要两侧确认的兼容策略（HELLO 只回 ACK）与建议的
   `CAPS_QUERY` 扩展，二者都**未实现**。
5. **必须真机验证的三件事**（详见 §1.6）：① split 的默认 1 ms gap 是否足够完成“收完请求 →
   校验/执行/组响应 → 备好 TX”；② 4 MHz 档位在当前 1 ms gap 下的预算不自洽（§3.4）；
   ③ 5/10/20 MHz 的线时表只是估算，不能当作能力承诺。

---

## 1. 主从角色、片选与事务

### 1.1 角色与物理约束

| 项 | 约定 | 依据/状态 |
| --- | --- | --- |
| 主机 | Edge/PC 侧 Linux `spidev`（`SpidevBackend`） | `spi_transport.py:472-538`；OrangePi 4 Pro 为 `sun60iw2`，SPI3 当前未启用（§5.5） |
| 从机 | RT1064（LPSPI 从机）；其他芯片见 §5.3 | 仅设计，未实现 |
| 时钟/位序 | SPI mode 0（CPOL=0，CPHA=0），8-bit，MSB-first | `SpiConfig` 默认 `mode=0`、`bits_per_word=8`，`SpidevBackend` 置 `lsbfirst=False`；`mode` 字段可配 0..3，但**本规格固定 mode 0** |
| 片选 | 低有效；`device` 即片选号，节点 `/dev/spidev<bus>.<device>` | Linux spidev 语义；MCU 用 LPSPI 硬件 PCS0 输入 |
| 单次 CS | 512 B（split 每相位）或 1024 B（single 整事务），不中途拆 CS | `SpidevBackend.xfer` 一次 `xfer2`；后端不得自行拆成多次片选（`spi_transport.py:444-468`） |
| 线路 | 3.3 V 逻辑、共地；具体排针/电平未核对 | 禁止凭型号猜引脚；E18/OrangePi 原理图待核对 |

主从是**主机驱动**的同步总线：从机不能发起事务、不能在没有 SCK/CS 时主动送数据，也不存在
“空闲时主动推送”。**SPI 不是字节流**：没有连续 `read()` 循环、没有 COBS 字节流定界、
没有“任意流”。每个 CS 边界就是一个有界槽位；跨槽只在显式 `MORE`/`CONTINUE` 时发生，
而且只用于**一条** v2 响应帧的分片（§2.4）。

### 1.2 一次槽交换：默认 split，single 仅可选

**split（默认，`turnaround_mode="split"`，`turnaround_gap_s=0.001`）**

```
主机: CS↓ [512B 请求槽] CS↑   等待 gap (默认 1ms)   CS↓ [512B 全 0x00 占位] CS↑
从机:       收请求槽，MISO 可输出 0        ← 在此窗口校验/执行/组响应 →     MISO 输出已备好的响应槽
主机 RX:    [前半 512B 忽略]                           [这条 CS 的 512B = 响应槽]
```

* 每条 CS 只承载**一个** 512 B 槽；两相位各一条 CS（`spi_transport.py:964-980`）。
* 请求相位主机不解析 RX 回显；从机在请求相位 MISO 输出 0（或上一条未取走的 pending 槽，
  主机会忽略；见 §1.4）。响应相位主机发 512 B 全零，从机必须在这个 CS 内把完整响应槽
  从 MISO 移出；主机只看这条 CS 的 RX（`spi_transport.py:974-980`）。
* 请求相位 CS 释放后，到响应相位 CS 开始前，是从机的软件周转窗口（默认 1 ms）。
  从机在 `turnaround_gap_s` 内必须完成：槽校验 → v2 解析/分发 → 组响应 → 算 CRC →
  把响应槽交给 TX DMA/中断并 arm 好。若 gap 不够就输出全 0（主机按成帧错误重试）。
* `turnaround_gap_s` 允许 0..1 s；`gap=0` 时相当于两次 CS 紧邻，不保证从机来得及。

**single（可选，`turnaround_mode="single"`）**

```
主机: CS↓ [512B 请求槽][512B 全 0x00 占位] CS↑
从机:       收请求槽，MISO 0      必须在第一段结束时已备好响应，第二段 512B 时钟内移出响应槽
主机 RX:    [前 512B 忽略]          [后 512B = 响应槽]
```

一条 CS 连续 1024 B（`spi_transport.py:981-986`），`turnaround_gap_s` 不生效。从机在收完请求槽
之前无法知道完整请求；必须在“请求帧已到达的部分”与“第二段时钟开始前”完成解析、执行、
组响应并把响应放入 TX FIFO/DMA。**这不是首版实现假设**：只有在从机 DMA/硬件实测能保证
同 CS 实时应答时才启用。对 RT1064 的默认建议是 split。

**主机侧时序常量**（`spi_transport.py:49-70, 278-345`）：

* `timeout_s` 是**每个 CS 相位/每次后端 `xfer`** 的硬时限（low 0.2 s / medium 0.1 s），
  不是整个逻辑请求的总时限。split 最坏等待 `2×timeout_s + turnaround_gap_s`（重试另计）。
* 一次逻辑请求的重试上限 `retries=2`（共 3 次尝试）；**重试换新的槽 seq 和新的 v2 seq**，
  并重新发 REQUEST；CONTINUE 续传复用本次 seq。
* 一次 split 交换：`transactions += 1`、`xfers += 2`；single：`transactions += 1`、`xfers += 1`。

### 1.3 请求/响应配对与序号

* 主机同一时刻只有**一个**未完成逻辑请求（`SpiTransport` 内部锁串行化；`spi_transport.py:648-674`、
  `:859-905`）。MCU 只需支持单 outstanding。
* 槽 `seq`：主机 `open()` 后从 0 开始，每次**尝试**先 `(seq+1)&0xFFFF`，所以首请求是 1；
  重试是新 seq；`CONTINUE` 用原 seq。MCU 必须原样回显请求 seq，包括 0 和回绕后的值。
* 内嵌 v2 帧的 `sequence` 必须等于槽 `seq`（主机检查：`spi_transport.py:938-945`）。
  主机 `_encode_agent_frame` 把 `build_frame` 的 COBS 与结尾 `0x00` 去掉后作为槽 payload
  （`spi_transport.py:582-595`）。
* 响应必须与请求命令语义匹配（`spi_transport.py:598-620`）：
  - `READ` 必须回 `READ_VALUE(14)` 且负载长度正好等于请求宽度；回 ACK、哪怕 status=0，
    主机也按 `SpiProtocolError` 处理（**不重试**）。
  - `WRITE`/`PING`/`HELLO` 只接受 `ACK(5)`；ACK 负载 `<请求命令, status>`；回显错误 →
    `SpiProtocolError`；status 不在允许集合 → `SpiRejected`（**不重试**）。
  - `WRITE` 成功 ACK 后，`write_value` 立刻再发 `READ` 并逐字节比对；不一致 →
    `SpiVerifyError`（`spi_transport.py:793-813`）。
* 协议错误/设备拒绝都不重试；只有可重试的成帧/序号/后端错误才重试（§4.7）。

### 1.4 从机状态机与空闲/忙/错误

建议从机实现为一个**单线程事件驱动**的链路状态机（DMA/中断只负责收满 512 B、送出 512 B
并唤醒任务；协议解析、CRC、v2 分发、组响应都在链路任务里做）。split 模式的状态：

| 状态 | 含义 | MISO | 退出/转移 |
| --- | --- | --- | --- |
| `IDLE`（空闲） | 没有 pending 响应、没有未完成分片 | 0 | CS↓ → `RECEIVING` |
| `RECEIVING`（收请求） | CS 低，RX DMA 收 512 B 槽 | 0（或上一条 pending 槽，主机忽略） | 收满 512 B 且 CS↑ → 校验：合法 REQUEST/CONTINUE → `PROCESSING`；全零（占位）→ 无请求，回 `IDLE`；无效 → `ERROR`/`IDLE` |
| `PROCESSING`（忙） | 校验槽 + CRC、解析 v2、分发、组响应 | —（此时没有 CS；若 CS 提前到来，见下） | 响应槽备好 → `PENDING`；失败/超时 → `IDLE` 并计数 |
| `PENDING`（待响应） | 已备好一个 512 B RESPONSE 槽，等下一条 CS 送出 | 下一条 CS 内输出该槽 | 下一条 CS 为全零占位且 CS↑：送达 → `IDLE`（若还有 MORE 分片则等 CONTINUE）；若该 CS 的 RX 是合法 REQUEST（主机放弃旧响应）→ 丢弃 pending，按新请求处理 |
| `ERROR`（瞬态错误） | 槽 CRC/格式错、CS 提前释放、RX overrun/TX underrun | 0 | 清 pending/分片/FIFO/DMA，下一条 CS 重新从 `IDLE` 开始；**不自动清 v2 会话** |

补充规则：

* **半途 CS 释放**：请求相位不足 512 B 就 CS↑ → 丢弃，不校验、不分发；响应相位不足 512 B →
  本次响应作废；都计数并回到 `IDLE`。
* **超长/多余时钟**：split 下每条 CS 只应有 512 B；若 CS 内出现 >512 B 时钟，超出部分忽略，
  只取前 512 B，按协议违规计数（主机原型 split 不会这样发）。
* **PROCESSING 期间又来一条 CS**：不排队、不并发。该 CS 的 MISO 输出 0（或旧 pending），
  请求不执行；主机随后会按成帧/超时错误重试。默认 1 ms gap 下正常不会发生。
* **新 REQUEST 隐含丢弃旧状态**：合法的新 REQUEST（seq 可与上一条相同或不同）取消旧
  pending 与旧分片状态，再按新请求执行（`spi_transport.py:907-946` 的重试语义）。
* **不做 seq 去重**：主机每次尝试都换新 seq，因此“相同 seq”不是重传；每个通过校验的
  REQUEST 都执行一次。`seq` 只用于配对，不用于判断重复。这样主机 `open()` 重置 seq 后
  再次从 1 开始也安全（见 §1.5）。代价是 WRITE 在 ACK 丢失后的重试会再次写同一个值
  （RAM 标量写幂等；PERSIST/有副作用命令禁止自动重试，见 §3.2、§6.5）。
* **没有请求时不执行任何 v2 命令**：MCU 不做定时采样并向 SPI 推送；采样/记录由主机
  轮询驱动（§3.2、§3.4）。

### 1.5 主机重启、MCU 复位与掉线

| 事件 | 主机侧 | MCU 侧要求 |
| --- | --- | --- |
| **主机 `close()`/`open()`** | `open()` 清空计数器与 `_sequence`（下一个请求 seq=1）；`faulted` 只在 `open()` 清除 | 允许 seq 变小或重复；下一个合法 REQUEST 正常执行并回显 seq；不得依赖“seq 必须递增”。若仍有旧 pending，会在新 REQUEST 的相位被忽略并替换（split）。 |
| **主机硬超时**（`_call_backend` 线程仍阻塞） | 置 `faulted=True`、`ready()=False`，**不重试**；必须 `close()`+`open()`（`spi_transport.py:988-1012`） | 事务可能仍在总线上；从机按自己的 CS 边界结束/超时复位即可。重新 `open()` 后主机从 seq=1 重来。 |
| **MCU 复位/重新上电** | 下一次请求会超时、坏魔数或被 ACK status=1 拒绝；原型**没有**自动重握手 | 会话回到未激活；boot token 变化。正式接入须重新 HELLO→CAPS 绑定（§4.9）；v1 原型没有已定义的恢复路径（若采用 §4.9 的兼容策略，需主机应用自行重发 HELLO，且不属于主机原型已实现握手）。 |
| **MCU 6 s 无有效命令** | 下一次命令会得到 ACK status=1（`AGENT_STATUS_VERSION`）→ `SpiRejected`；**不重试** | `agent.c` 现有语义：`Agent_Process()` 到期 `reset_session(false)`（`E18/code/core/agent.c:683-690`）；端口必须周期调用 `Agent_Process`。主机必须在 6 s 内至少有一条有效命令（READ 轮询/Heartbeat），过期后须重新建立会话（见 §4.9）。 |
| **总线噪声/坏槽** | 成帧错误可重试（新 seq）；重试用尽抛错，传输仍可用 | 见 §4.7；坏请求不执行，坏响应由主机重试。 |

> **实现提醒**：`HELLO` 成功后 `agent.c` 会依次产生 ACK 和 CAPS 两个 v2 帧，二者 seq 相同
> （`E18/code/core/agent.c:514-525`）。v1 主机一次只接收一个响应帧；SPI 端口必须只把 ACK 放入
> 响应槽，第二个帧（CAPS）不能混入，否则主机会把它当“期望之外的命令”并报不可重试的
> `SpiProtocolError`。原型未实现自动 HELLO/会话恢复，见 §4.9。

> **主机硬超时的残余风险**：`_call_backend` 到期只是把阻塞在 `spidev.xfer2` 的工作线程
> 遗弃（daemon），`close()` 不能取消它（`docs/SPI传输原型.md` §5.3）。若旧线程稍后返回，
> 可能影响重开后的后端/从机状态；生产需要用可取消的内核/驱动超时或有界重建。MCU 侧按
> 自己的 CS 边界与 gap 恢复，不能假定主机已停发旧事务；真机验收必须先测硬超时后的重开
> 与从机再同步（§6.3）。

### 1.6 时序约束（**必须硬件验证**，不得假定）

1. **默认 split 的 gap 是硬约束**：从机要在 `turnaround_gap_s`（默认 1 ms）内完成
   校验/CRC → v2 分发/执行 → 组响应/CRC → 交给 TX DMA/中断。1 ms 对 RT1064 的 1 kHz
   tick 调度偏紧：若链路任务被采样任务或中断延迟，响应相位可能来不及；建议链路任务优先级
   高于采样（例如 6，高于现有 sample 的 5；同时确认不会饿死业务控制任务，具体优先级按
   整车任务实测调整），或把 gap 调大（代价是每次交换多等 gap）。**必须用逻辑分析仪/示波器量**：
   CS↑(请求) 到 CS↓(响应) 的实际间隔、SCK 频率、首字节 MISO 是否在第一个响应 SCK 沿前稳定。
2. **single 模式不是软件默认路径**：连续 1024 B 同 CS 下，从机在请求槽结束前就必须备好
   响应；对 RT1064 LPSPI 从机，DMA/FIFO 能覆盖到什么 clock、是否必须先收完再发，均未验证。
   在真机证明前，**不要**把 MCU 端口写成假设 single 可用。
3. **响应未就绪时输出全 0 槽**，让主机得到“魔数错误”（可重试），而不是输出半截/带旧 CRC
   的槽（可能变成不可重试的 v2 协议错误，或误 ACK）。
4. **每个 512 B 相位必须远小于 `timeout_s`**（low 0.2 s / medium 0.1 s）；硬超时会让主机
   `faulted` 并要求重新 `open()`。
5. 以上都是**待实测**；`5/10/20 MHz` 的估算见 §3.3，不能当作支持承诺。

---

## 2. 帧、CRC 与分片

### 2.1 512 B 槽布局（小端）

```
偏移   长度  字段          规则
0..1   2     magic         "SP" = 0x53 0x50（线上顺序 'S','P'）
2      1     version       0x01（槽版本；与 v2 的 version=2 是两层，不要混）
3      1     type          1=REQUEST，2=RESPONSE，3=CONTINUE
4      1     flags         bit0=MORE（仅 RESPONSE 有效）；bit1..7 必须 0
5      1     reserved      必须 0
6..7   2     seq           u16 LE；主机每次尝试递增；CONTINUE 复用同一 seq
8..9   2     payload_len   u16 LE，0..500；v1 的 REQUEST/RESPONSE 为完整 v2 帧长（6..486）
10..11 2     crc16         u16 LE，CRC-16/CCITT-FALSE 覆盖 slot[0:10] + payload
12..   最多 500  payload   恰好一个去 COBS 的 v2 逻辑帧（CONTINUE 时为空）
其余   填充  0x00          发送方零填充；接收方忽略 padding（不参与 CRC）
```

实现对照：`spi_transport.py:72-77`（前缀结构）、`:211-226`（编码）、`:229-271`（解码）。
编码顺序是 `前缀(10 B) + crc(2 B) + payload + 零填充`；注意 CRC 字段在 offset 10..11。
主机 `decode_slot` 校验顺序：槽长度=512 → magic → version → type → expected_kind →
flags → reserved → payload_len≤500 → CRC → 期望 seq（`spi_transport.py:242-270`）。
MCU 应至少做同样严格的校验，且必须在 CRC 通过后才把帧送入 v2 分发。

### 2.2 CRC-16/CCITT-FALSE

* 参数：poly=`0x1021`，init=`0xFFFF`，refin=false，refout=false，xorout=`0x0000`；
  校验值：`CRC16("123456789") == 0x29B1`。
* 覆盖范围：`slot[0:10]`（magic..payload_len，**不含** CRC 字段本身）+ `slot[12:12+payload_len]`
  （只覆盖有效负载，**不覆盖**尾部 0 填充）。结果以 u16 LE 写入 `slot[10:12]`。
* 主机实现：`spi_transport.py:84-105`；测试用独立逐位算法交叉验证 CRC 与槽格式
  （`tests/test_spi_transport.py:44-81`）。
* CRC16 只做随机错误检测，不是认证/加密；不要把“CRC 通过”当作安全边界。
* 每槽各自校验；多槽分片的每个响应槽都独立带 CRC。

### 2.3 槽内 v2 逻辑帧

```
offset 0: version = 2
offset 1: command
offset 2..3: sequence u16 LE（必须 == 槽 seq）
offset 4..5: payload_len u16 LE（0..480）
offset 6..: payload（≤480）
```

即 `wire.build_frame()` 去掉 COBS 与结尾 `0x00` 后的字节（`agent_protocol.py:202-220`、
`spi_transport.py:582-595`）。因此：

* **SPI 线上没有 COBS，也没有 0x00 定界**；帧长由槽 `payload_len` 给出，payload 内允许 0x00。
* 单帧最大 486 B（6+480）；槽容量 500 B；现有全部 v2 帧都能单槽容纳（v1 不设 MORE，
  RESPONSE 的 `payload_len` 即完整帧长；若未来分片，单片可以小于 6 B，但拼接后必须是完整帧）：
  - `GROUP_SAMPLE` 32 个 4 B 字段：6+17+128 = 151 B；
  - `LOG_EVENT` 最长：6+19+192 = 217 B；
  - `IMAGE_CHUNK`：6+28+452 = 486 B（正好上限）；`LOG_SET` 最长：6+480 = 486 B。
* `payload_len` 上限 500 是槽容量，不表示 v2 允许更长；v1 的 REQUEST/RESPONSE 的
  `payload_len` 必须等于 `6 + 内层 payload_len` 且内层 ≤480；CONTINUE 为 0。
* v2 的 COBS 只保留在 MCU 端口内部：见 §4.2/§4.3（为了原样复用 `Agent_RxBytes`/`Agent_PortSubmit`）。

### 2.4 分片与重装（MORE / CONTINUE）

* 主机只接受**一条** v2 响应帧；响应可以拆成多个 RESPONSE 槽，最多
  **4 个**（含第一片；`SPI_MAX_RESPONSE_SLOTS=4`，`spi_transport.py:63-64`）。
* 第 i 片 `type=RESPONSE`、`seq=原请求 seq`、`flags` 的 bit0=`MORE=1`（不是最后一片时）；
  最后一片 `MORE=0`。主机收齐后在槽位层按序拼接，再只做一次 `wire.parse_frame`
  （`spi_transport.py:907-945`）。
* 主机看到 `MORE=1` 后，用 **CONTINUE** 槽做下一次槽交换：`type=3`、同 seq、
  `payload_len=0`、`flags=0`、`reserved=0`、payload 空、CRC 合法。主机对 CONTINUE 的响应
  仍期望 `RESPONSE`、同 seq（`spi_transport.py:925-937`）。
* 每个响应槽独立校验 CRC/type/seq；某片 CRC 错 → 主机整轮重发新 REQUEST（新 seq），
  不在旧分片上续拼；新 REQUEST 隐含要求从机丢弃旧分片状态（`spi_transport.py:925-937` 的
  `test_fragment_crc_error_restarts_whole_request`）。从机在 CS 释放或新 REQUEST 时丢弃
  未发完的分片。
* 主机端限制：`MORE` 若出现在第 4 片仍为 1 → `SpiFramingError(kind="fragments")`（可重试）。
* **v1 从机不设置 MORE**：因为 v2 单帧 ≤486 B ≤ 500 B，一条响应永远装得下；`MORE/CONTINUE`
  只为未来放宽 v2 帧长、或多帧封装（当前明确禁止）保留。MCU 收到意外 CONTINUE（没有活跃
  分片）时应输出全 0 响应槽并计数，不解析为命令。
* 请求**永不跨槽**；不允许一块多帧；不允许把 COBS 字节流塞进 SPI（`spi_transport.py:15-18`）。

### 2.5 黄金向量（由落盘 `spi_transport.py` 实际生成并 `decode_slot` 校验）

以下每行 = 12 B 槽头 + 内嵌 v2 帧；**其余 512−长度字节全 0**。槽头 12 B 依次为
`magic(2) version(1) type(1) flags(1) reserved(1) seq(2) len(2) crc(2)`。

| 含义 | 槽头（hex） | 内嵌 v2 逻辑帧（hex） |
| --- | --- | --- |
| PING 请求 seq=1 | `53 50 01 01 00 00 01 00 06 00 67 00` | `02 0f 01 00 00 00` |
| ACK OK（PING 应答）seq=1 | `53 50 01 02 00 00 01 00 08 00 88 c8` | `02 05 01 00 02 00 0f 00` |
| WRITE 请求 seq=2，addr=0x20000000，width=4，值=0x11223344 | `53 50 01 01 00 00 02 00 0f 00 fa 9a` | `02 04 02 00 09 00 00 00 00 20 04 44 33 22 11` |
| ACK OK（WRITE 应答）seq=2 | `53 50 01 02 00 00 02 00 08 00 0d df` | `02 05 02 00 02 00 04 00` |
| READ 请求 seq=3，addr=0x20000000，width=4 | `53 50 01 01 00 00 03 00 0b 00 9a 29` | `02 0d 03 00 05 00 00 00 00 20 04` |
| READ_VALUE 应答 seq=3，值字节 `44 33 22 11` | `53 50 01 02 00 00 03 00 0a 00 4b f7` | `02 0e 03 00 04 00 44 33 22 11` |
| ACK 拒绝 seq=4：READ 0x0/4 → status=4（ADDRESS_ZERO） | `53 50 01 02 00 00 04 00 08 00 ce a3` | `02 05 04 00 02 00 0d 04` |
| CONTINUE seq=2（空负载） | `53 50 01 03 00 00 02 00 00 00 64 c8` | （无；500 B 全 0） |

补充：`CRC16("123456789")=0x29B1`；`payload_len` 与 v2 长度均小端。示例中的
`0x20000000` 是 RT1064 的 DTCM 地址窗口起点（见 §5）。v2 `seq` 必须与槽 `seq` 一致
（上表均已一致）；若把 seq=1 的 v2 帧装进 seq=2 的槽，主机报 `SpiSequenceError` 并重试。

### 2.6 校验失败时的主机行为（MCU 据此决定“静默”还是“回帧”）

| 失败点 | 主机结果 | 是否重试 | MCU 应对 |
| --- | --- | --- | --- |
| 槽短读/返回长度不符/魔数/版本/类型/flags/reserved/长度/CRC/槽 seq 不符 | `SpiFramingError` 或 `SpiSequenceError` | 是（新 seq 重发 REQUEST） | 不要回无效帧；响应相位输出全 0 槽即可 |
| 响应槽合法但 payload 不是合法 v2 逻辑帧（长度/版本错） | `SpiProtocolError`（`parse_frame` 返回 None） | **否** | 必须保证响应槽里是合法 v2 帧；做不到就输出全 0 槽 |
| 响应 v2 seq 与槽 seq 不同 | `SpiSequenceError` | 是 | 回显请求 seq |
| 响应命令不符（如 READ 回 ACK OK；或 expect 之外命令） | `SpiProtocolError` | **否** | 严格按 §1.3 映射命令 |
| ACK 回显命令错/负载≠2 | `SpiProtocolError` | **否** | ACK 负载必须是 `<请求命令, status>` |
| ACK status 非允许值（默认只允许 0） | `SpiRejected` | **否** | 沿用 `agent.c` 状态码，不要自造 |
| 后端主动 `TimeoutError`/`OSError` | `SpiTimeoutError`/`SpiIoError` | 是 | 正常 |
| 主机 join 超时（后端仍阻塞） | `SpiTimeoutError(retryable=False)`→`faulted` | 否；须 close/open | 保持 CS 边界自恢复 |

结论：**宁可让主机看到“全 0 槽”并重试，也不要回一个 CRC 正确但语义/内层 v2 非法的槽**
（后者多数是不可重试错误）。所有失败都不得触发 WRITE/PERSIST 等副作用；只有完整通过槽
校验 + v2 解析的 REQUEST 才分发。

### 2.7 与 protocol v2 的复用边界

| 层 | 处理方 | SPI 下是否复用 |
| --- | --- | --- |
| 命令号、payload 布局、ACK 状态码、`<BBHH>` 头、v2 版本=2、小端整数、标量字节序按 CAPS | `agent_protocol.py`、`agent.c`、`protocol/agent-v2.txt` | **复用，不改** |
| 会话（HELLO 激活、6 s 超时）、地址/宽度/对齐/窗口校验、写后读回、LOG/Flash 语义 | `agent.c` + 端口 | **复用**（受 v1 命令子集限制，见 §4.9） |
| COBS 字节流 + `0x00` 定界 | USB/UART 线层 | **SPI 线上不用**；只在 MCU 端口内部做编解码以复用 `Agent_RxBytes`/`Agent_PortSubmit` |
| 槽魔数/版本/type/flags/seq/长度/CRC16、MORE/CONTINUE、主从事务 | `spi_transport.py` 槽层（新） | SPI 新增；不进入 v2 帧内容 |
| `wake_cdc_port` DTR/RTS、pyserial 打开、字节流 worker、`SerialTransport._reply` | USB CDC 专有 | **不复用**；`spi_transport.py` 独立实现 |
| 异步推送（`GROUP_SAMPLE`、`LOG_EVENT`、`IMAGE_CHUNK`） | v2 原本由 MCU 主动发 | v1 **不支持**；SPI 只能由主机时钟拉取（见 §4.10） |
| `HELLO → ACK + CAPS` 两帧回复 | v2 现有语义 | 单响应槽放不下两帧（且主机原型只接受一个响应帧）；见 §4.9 |

`agent_protocol.py` 与 `agent.c` 不需要为 SPI 改动；需要新增的是 MCU 侧链路层与端口
（§4），以及主机侧将来的 `HELLO/CAPS`、轮询扩展（§4.9/§4.10，未实现）。

---

## 3. 能力与低速预算

### 3.1 主机原型的两档降级常量（`spi_transport.py:348-419`）

| 项 | `low` | `medium` |
| --- | ---: | ---: |
| `speed_hz` | 1,000,000 | 4,000,000 |
| `timeout_s` / `retries` | 0.2 s / 2 | 0.1 s / 2 |
| `max_slots` | 8 | 16 |
| `max_groups` | 2 | 4 |
| `min_period_ms` | 100 | 50 |
| `short_record_seconds` | 30 | 60 |
| `read_values` / `short_recording` / `write_requires_ack` | true / true / true | true / true / true |
| `image` / `high_rate_vofa` / `long_recording` / `log_stream` / `log_flood` | 全 false | 全 false |

`SPI_DISABLED_FEATURES = ("image", "high_rate_vofa", "long_recording", "log_stream", "log_flood")`。
`SpiProfile` 是**主机侧策略常量，不是协商结果，也不由传输层强制执行**；
`config_for_profile()` 只设置 speed/timeout/retries，不设置 `turnaround_mode/gap`（因此用默认
split + 1 ms）。`max_slots/max_groups/min_period/short_record` 目前没有任何 SPI 代码读取；
正式接入时由上层/Watch 策略使用。**MCU 侧 v1 SPI 构建应主动关闭这些能力位**，不要靠主机
策略“碰巧不调用”。

### 3.2 保留与关闭（v1 建议）

| 能力 | v1 口径 | 说明 |
| --- | --- | --- |
| PING / READ 单标量 / 带 ACK 的 RAM WRITE + 读回 | **保留** | 原型 `ping/read_value/write_value` 已实现；写必须 `ACK status=0` 再 READ 比对 |
| 基础 Watch | **保留（目标，待接入）** | v1 用主机周期 `read_value` 轮询；不是 GROUP_SAMPLE，无 MCU 时间戳/同组原子性；见 §3.2、§3.4、§4.10 |
| 短录 | **保留（目标，待接入）** | 仅限 `short_record_seconds`（low 30 s / medium 60 s），从 READ 轮询结果记；不等于长录/高速波形 |
| 高率 VOFA | **关闭** | VOFA 是主机侧 UDP JustFloat（`vofa.py:14-70`），高率依赖高采样率；v1 SPI 不供 GROUP_SAMPLE，也到不了 1 kHz 组率（§3.5） |
| 图像（188×120 GRAY8 等） | **关闭** | `AGENT_ENABLE_IMAGE=0`；CAPS 的 image 位必须为 0；估算见 §3.5 |
| 长录 | **关闭** | 超过 30/60 s 的连续记录不在 v1；不承诺 10 min 持续高速 |
| LOG 流 / LOG 洪泛 | **关闭** | SPI 构建建议 `AGENT_ENABLE_LOG=0`；CAPS_EXT 的 LOG 位为 0；原型无 LOG_EVENT 拉取 |
| PERSIST（Flash 保存） | **关闭（v1 可选但不启用）** | 原型不实现；重试自动重发 WRITE 的语义对 Flash 擦写不安全；需单独设计幂等/不重试/读回确认后再启用 |
| STATS / CAPS_EXT | 可选 | 需要先有 HELLO/CAPS 引导；原型未接入 |
| 业务命令位（CAPS_EXT bit3） | 保留不用 | 不定义 |

保留能力在 MCU 构建上的建议：`AGENT_ENABLE_IMAGE=0`、`AGENT_ENABLE_LOG=0`、
`AGENT_ENABLE_PARAM_FLASH=0`；`AGENT_ENABLE_STATS` 可按需；物理链路只启用 SPI，不初始化
USB CDC。若将来打开 LOG/Flash，必须重新过能力预算与安全设计（不能仅改宏）。

### 3.3 时钟与交换时间估算（**理论值，不含 spidev/调度/CS 建立/从机处理**）

记 SCK 频率 `f`（MHz）。一个 512 B 槽 = 4096 bit，线时 `T_slot = 4096/f` µs；
split 一次交换（默认 gap=1000 µs）`T_split = 2·T_slot + 1000` µs；
single 一次交换 `T_single = 8192/f` µs。上限（零开销）分别 `1e6/T_split`、`1e6/T_single`
次/s；“70%”= 按上述时间预算的 70% 折算。

| SCK | 单槽 512 B | split 交换（gap=1 ms） | split 上限 | split@70% | single 交换 | single 上限 | single@70% |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 1 MHz | 4.096 ms | 9.192 ms | 108.8/s | 76.2/s | 8.192 ms | 122.1/s | 85.4/s |
| 4 MHz | 1.024 ms | 3.048 ms | 328.1/s | 229.7/s | 2.048 ms | 488.3/s | 341.8/s |
| 5 MHz | 0.819 ms | 2.638 ms | 379.0/s | 265.3/s | 1.638 ms | 610.4/s | 427.2/s |
| 10 MHz | 0.410 ms | 1.819 ms | 549.7/s | 384.8/s | 0.819 ms | 1220.7/s | 854.5/s |
| 20 MHz | 0.205 ms | 1.410 ms | 709.4/s | 496.6/s | 0.410 ms | 2441.4/s | 1709.0/s |

读法（全部为估算）：

* **只有 1 MHz 的 `low` 档有明确主机常量**；4 MHz 的 `medium` 是第二档；5/10/20 MHz 只是
  可行性估算点，主机原型没有对应 profile，不能宣称已支持。
* 默认 split + 1 ms gap 下，即使 20 MHz 也最多约 709 次交换/s；因此“32 路 ×4 B @1 kHz
  每 1 ms 一帧”在默认 split 下**结构性不可达**（需要 1000 次/s）。要进入 1000 次/s 的
  70% 预算，single/无 gap 至少约 **11.7 MHz**（`1000/0.7 × 8192 / 1e6`）。
* 每次交换的线上数据只有 1024 B（split），READ 的 4 B 有效数据只占 0.4%；v1 的代价是
  简单和有界，不是高效率。未来若允许一个槽装多帧可减少交换次数，但原型明确一槽一帧。

### 3.4 档位自洽性核算（**重要发现；已同步 transport-fallback 设计，最终档位需 lead 确认**）

按“基础 Watch = 每变量一次 READ、一个交换”的 v1 最低实现路径核算（split 默认 1 ms gap）：

| 档位 | 轮询量 | 每秒交换 | 线时（split，g=1 ms） | 占周期 | 结论 |
| --- | --- | ---: | ---: | ---: | --- |
| low | 8 变量 / 100 ms | 80/s | 8×9.192 = 73.5 ms / 100 ms | **73.5%** | 能放下（剩 26.5 ms），但略高于 70% 口径；最多 7 个/100 ms 才 ≤70%（64.3%） |
| medium | 16 变量 / 50 ms | 320/s | 16×3.048 = 48.77 ms / 50 ms | **97.5%** | 只剩 1.23 ms，任一 spidev/调度抖动即超时；**按默认 gap 不可稳定实现**，与 70% 口径矛盾 |

* medium 要在 50 ms 内做 16 次交换并保持 70% 线时，必须满足 `16×(2.048 ms + g) ≤ 35 ms`
  → **`g ≤ 0.14 ms`**；即便按 100% 线时也只允许 `g ≤ 1.08 ms`，默认 1 ms 已无余量。
* 可行修正（需实测后选）：① 把 medium 的 `turnaround_gap_s` 降到 ~0.1–0.2 ms 并验证
  RT1064 能在 gap 内完成响应（优先级/中断/DMA 都要测）；② 保持 1 ms gap 时把 medium 放宽为
  ~11 变量/50 ms（70% 内）或 16 变量/100 ms（约 49%）；③ 把 medium 提到 10 MHz（split
  320/s 占 58.2%，但 10 MHz 本身是待验证档）；④ 减到每 50 ms 只轮询 8 个关键量。
* low 也需要确认 1 ms gap 下 8 次交换能稳定完成（73.5% 已接近满负荷）；建议首版先用
  **≤6–7 变量/100 ms** 或把 gap 实测下调后再按 8 变量验收。
* 以上全部基于“每变量一次 READ 交换”。若未来实现“一次设计好的 PULL 返回一组帧”，可减少
  交换次数，但那是 §4.10 的未实现扩展，且当前原型一槽一帧。

> 结论：**`SPI_PROFILE_LOW/MEDIUM` 是原型初值，不是已验收配置**。`medium` 的
> `16/50 ms` 与默认 `turnaround_gap_s=1 ms` 不自洽；在真机测出稳定 gap 之前，不建议把
> medium 写进对外能力承诺。本文其余部分不依赖该档位数字。

### 3.5 高负载估算（默认关闭，不承诺）

| 场景 | 每次交换携带 | 需要交换/s | 70% 预算所需 SCK（single/无 gap 估算） | 默认 split（gap=1 ms） |
| --- | --- | ---: | ---: | --- |
| 32×4 B @1 kHz（同组 `GROUP_SAMPLE`） | 151 B 原始 v2 帧 → 一槽 | 1000/s | **≥11.7 MHz** | 20 MHz 也仅 709/s 上限 → 不可达 |
| 188×120 GRAY8 @30 FPS（每 452 B 一块，IMAGE_CHUNK 原始 486 B） | 486 B → 一槽 | 1497/s | **≥17.5 MHz**（仅图像） | 20 MHz 上限 709/s → 不可达 |
| 图像 + 32×1 kHz 同时 | 一槽一帧 | 2497/s | **≥29.2 MHz** | 不可达；20 MHz single 上限 2441/s 也 <2497/s |
| 高率 VOFA | 依赖上面的采样率 | 同 Watch 所需 | 不单独估算 | 关闭 |
| LOG 洪泛 | 最长 217 B/条，无固定上限 | 无界 | 不估算 | 关闭 |

* 32×1 kHz 单场景即使 single 20 MHz 也仅约 `1000/2441 = 41%` 线时（70% 预算内），
  但需要 single 模式/缩短 gap、GROUP_SAMPLE 拉取扩展、以及 20 MHz 信号完整性验证；
  **v1 不实现、不承诺**。
* 图像单场景在 single 20 MHz 约 `1497/2441 = 61%` 线时，理论进 70% 预算；但与 32×1 kHz
  合计为 102% 线时，20 MHz 不可能。原型没有图像，profile 也明确关闭。
* 长录：`low` 30 s / `medium` 60 s 是 profile 上限；更长时间、高速率、掉电/断线恢复、
  10 min 持续吞吐均未验证。T2 计划中的“512 B 每秒 1000 次、10 min、P95 延迟、CPU 峰值”
  仍是真机验收项（`docs/下一阶段实施计划与香橙派部署审计.md:204-209`），本文不声称已达成。

### 3.6 待实测清单（能力侧）

- [ ] 逻辑分析仪测 SCK 实际频率、mode 0 相位、CS 宽度（512/1024 B 对应时钟数）、CS↑→CS↓ gap。
- [ ] RT1064 在 1/4/5/10/20 MHz 下 split 的响应就绪时间；最小稳定 `turnaround_gap_s`。
- [ ] `low` 8 变量/100 ms、`medium` 16/50 ms（或调整后档位）连续 60 s 的缺口/重试/超时。
- [ ] 10 min 持续 READ 轮询、P95 往返时延、两侧 CPU 占用、队列峰值。
- [ ] single 模式若启用：从机 DMA 实时性、20 MHz 信号完整性/误码。
- [ ] 32×1 kHz / 图像（若未来解禁）按 §3.5 条件重新评估，不沿用本表估算当承诺。

---

## 4. MCU 从机实现规格（可移植）

> 本章是**要实现的行为规格**，不是已有代码。建议文件（名字均为建议）：
> 通用槽/状态机 `E18/code/core/agent_spi_link.c/.h`，平台端口
> `E18/code/port/rt1064_spi/agent_port.c/.h`。不要修改 `agent.c`、`agent_log.c`、`agent_image.c`、
> `flash/*` 来塞芯片代码；不要修改逐飞 `zf_driver_spi.*` 来适配从机。

### 4.1 端口职责与替换点

SPI 链路端口必须提供（与 `agent.h` 的现有端口约定一致，`docs/porting/README.md:35-53`）：

| 能力 | SPI 端口要求 |
| --- | --- |
| 收请求 | 每相位固定 512 B（split），CS 低期间由 DMA/中断收齐；收满且 CRC 通过才处理 |
| 发响应 | 在响应相位 CS 内由 MISO 送出 512 B 槽；未就绪输出全 0；不部分输出有效槽 |
| 喂 v2 | 把槽内原始 v2 帧重新 COBS 编码 + `0x00` 后调用 `Agent_RxBytes`（复用现有解析/分发） |
| 收 v2 响应 | 实现 `Agent_PortSubmit(channel,data,length)` 的非阻塞入队；保留当前请求 seq 的 CONTROL 响应 |
| 会话推进 | 周期调用 `Agent_Process(now_ms)`；采样任务调用 `Agent_SampleV2`（无组时无输出） |
| 时间/身份 | `Agent_PortIdentity` 填 build ID、boot token、big_endian=0；`Agent_PortLock/Unlock` 短临界区 |
| 内存窗口 | `Agent_PortMemoryAllowed` 沿用 RT1064 两段白名单（与主机 `Workbench` 一致） |
| 统计 | `Agent_PortStats` 填 v2 `STATS` 的 11 个 u32；字段语义见 §4.7，不改变 v2 布局 |
| 无 USB | 不调用 `app_usb_*`、`usb_cdc_*`、`wake_cdc_port`；不创建 USB 接收线程/任务 |

现有 `agent_port.c` 中可复用的只有平台相关部分（内存窗口、读/写访问、锁、身份、
DWT 计时、统计结构）；`tx_task`/`Agent_PortSubmit` 里的 USB StreamBuffer 发送路径与
`Agent_PortStart` 的 USB 唤醒是 RT1064 USB 专有，需要改为 SPI 版本（或把通用部分抽出）。
`Agent_RxBytes` 的 COBS 输入要求保持不变：每帧完整 COBS 字节 + 结尾 `0x00`。

### 4.2 接收路径（槽 → 原始 v2 → `Agent_RxBytes`）

1. RX DMA 收 512 B 请求槽到 `rx_slot[512]`；CS 释放且收满后校验（§2.1/§2.6）。
2. `type=REQUEST`：`payload = rx_slot[12:12+len]`；校验内层 v2：version=2、
   `len == 6 + inner_len`、`inner_len ≤ 480`、`inner_seq == slot.seq`。
3. 把该原始帧重新做 COBS 编码，追加 `0x00`，调用 `Agent_RxBytes(encoded, n)`。
   - 编码器实现必须与 `agent.c:78-138` 的 COBS 规则一致（含 0xFF 分块与结尾 0 定界）；
     这是端口内的私有有界缓冲（最大约 489 B），不改变 v2 线上格式。
   - 只需支持“一槽一帧”，不用实现跨槽请求重组。
4. `Agent_RxBytes` 在调用返回前同步产生响应（除未来 GROUP_SAMPLE）；端口在调用后用
   §4.3 的规则从队列里取当前 seq 的响应。
5. 槽校验失败/内层帧非法：**不调用** `Agent_RxBytes`，不执行命令，不计会话活动；
   响应相位输出全 0；增加链路错误计数（不影响 v2 会话）。
6. 合法但命令不支持/长度错：照常送 `Agent_RxBytes`，由 `agent.c` 回 ACK 状态 1/2/3 等；
   这些是正常 v2 应答，原样返回。

### 4.3 发送路径（`Agent_PortSubmit` → 原始帧 → 512 B 响应槽）

`Agent_PortSubmit` 收到的是 `agent.c` 编好的**完整 COBS 帧**（带结尾 `0x00`）。SPI 端口处理：

1. 拷贝入有界响应队列（静态缓冲；`Agent_PortSubmit` 仍保持非阻塞；队列满返回 -1 并
   `stats.dropped[channel]++`）。
2. 取出时做有界 COBS 解码（`0x00` 结尾 → 原始帧），校验 v2 头：version=2、
   `len == 6 + inner_len`、`inner_len ≤ 480`、总长 ≤486；非法则丢弃并计数（不能放入槽）。
3. 响应选择（v1）：只取**当前请求 seq** 的 CONTROL 帧；`READ` 应得到 `READ_VALUE`，
   `WRITE/PING/HELLO` 等期望 ACK。若同一 seq 连续产生多帧（HELLO 的 ACK + CAPS）：
   v1 取第一帧（ACK），其余同 seq 的 CONTROL 帧丢弃（或由 §4.9 的 CAPS 扩展单独缓存）。
   旧的、非当前 seq 的 control 帧在发新 REQUEST 前清掉，避免迟到应答被误当本次响应。
4. 组 512 B 响应槽：`type=RESPONSE`、`seq=请求槽 seq`、`flags=0`（v1 永不 MORE）、
   `reserved=0`、`payload_len = 原始 v2 帧长`、CRC 覆盖 `slot[0:10]+payload`、其余 0。
5. 若当前 seq 没有任何可用响应（队列满/解码失败/agent 未响应）→ 响应相位输出全 0
   （不要用别的 seq 的帧凑数）；主机按成帧错误重试。
6. `CONTINUE` 不产生新的 v2 命令响应：有活跃分片时下一相位送出下一片；v1 不设 MORE、
   没有活跃分片，收到 CONTINUE 时下一相位输出全 0。

注意：`Agent_PortSubmit` 的通道枚举 `AGENT_CONTROL/AGENT_TELEMETRY/AGENT_IMAGE` 仍保留；
v1 只实际使用 CONTROL（响应）和少量 TELEMETRY 队列（未来 PULL 扩展）；IMAGE 关闭。
**不要**把 `Agent_PortSubmit` 改成阻塞等待 SPI 时钟，也不要让采样任务等待总线。

### 4.4 v1 命令支持矩阵与响应映射

| v2 命令 | 请求 | 期望响应 | v1 状态 |
| --- | --- | --- | --- |
| `HELLO(0)` | 空 | ACK OK（+ CAPS 第二帧，v1 丢弃/由扩展取） | 主机原型未定义握手；仅在 §4.9 兼容策略下可由应用手工发 `xfer(0)` 临时建立会话（需两侧确认）；6 s 过期 |
| `PING(15)` | 空 | ACK OK | 已支持（需活动会话） |
| `READ(13)` | `<IB>` addr,width | `READ_VALUE(14)` + width 字节 | 已支持；addr/width 校验沿用 `agent.c:260-283, 431-450` |
| `WRITE(4)` | `<IB>` addr,width + data | ACK OK | 已支持；ACK 后主机自动 READ 读回（`spi_transport.py:793-813`） |
| `CAPS(8)` | 作为请求 | CAPS | **未实现**；建议扩展（§4.9） |
| `CAPS_EXT(29)` | 空 | CAPS_EXT u32 | 未接入；需先有 CAPS；可作为普通 xfer(29, expect=29) |
| `STATS(12)` | 空 | STATS | 未接入；需先有 CAPS_EXT |
| `GROUP_SET(9)/CLEAR(10)` | … | ACK | 未接入；返回 ACK 但采样帧无法推送（§4.10） |
| `GROUP_SAMPLE(11)` | —（MCU 主动） | — | **v1 不推送**；需 PULL 扩展 |
| `LOG_SET(19)/LOG_STATS(21)` | … | ACK/LOG_STATS | 关闭（`AGENT_ENABLE_LOG=0`） |
| `LOG_EVENT(20)` | —（MCU 主动） | — | 关闭 |
| `PERSIST(22)` | `<IB>` + data | ACK | 关闭/不启用（重试安全待设计） |
| `IMAGE_CTRL(16)/IMAGE_CHUNK(17)` | … / 主动 | ACK / — | 关闭（`AGENT_ENABLE_IMAGE=0`） |
| 其他/未实现命令 | — | ACK status=COMMAND(2) | 由 `agent.c` 默认分支产生 |

**会话前提**：现有 `agent.c` 只在 `HELLO` 后置 `s_session_active=true`；非 HELLO 命令在
未激活时会回 ACK status=1（`agent.c:527-532`）。所以“原型直接读/写现有固件”存在缺口：
若不先建立会话，PING/READ/WRITE 都得到 `SpiRejected`；而 `spi_transport.py` 的 `ping()`
并不会自动 HELLO，主机原型文档也明确当前 `xfer(CMD_HELLO)` 不是原串口握手语义
（`docs/SPI传输原型.md` §6.3）。§4.9 的兼容策略只是 bring-up 建议，不是已实现握手。

### 4.5 队列、缓冲与内存（建议值，按链接图调整）

* `rx_slot[512]`、`tx_slot[512]`：静态、32 B 对齐（DMA 用），放非缓存区或做 cache 维护。
* `raw_frame` 队列元素：`{uint16_t len; uint16_t seq; uint8_t channel; uint8_t raw[486];}`；
  CONTROL 可只留 1–2 项（单 outstanding，同步响应）；TELEMETRY 4–8 项（未来 PULL）；
  IMAGE 0（关闭）。另加一个 `tx_slot` 的 486 B 原始帧拼装缓冲。
* `Agent_RxBytes` 内部有约 1 KB 静态 RX 缓冲（`agent.c:14-17`：488 B 编码缓存 + 486 B 解码缓存），
  无需再复制大缓冲。
* Flash/LOG 关闭时不会引入额外 RAM 压力；不要为了 SPI 增大 `TELEMETRY_BYTES=6144` 等
  现有 USB 常量（SPI 端口自己按需定义小队列即可）。
* 所有队列/状态由 `Agent_PortLock/Unlock`（FreeRTOS 短临界区）保护；DMA 缓冲只由链路
  任务/中断访问，不能用临界区包住 DMA 完成等待。
* 队列满时按 v2 统计语义丢帧计数，不能覆盖正在发送的槽；控制响应丢失由主机重试补偿。

### 4.6 中断与任务协作

* 建议链路任务负责：等“CS 相位完成/请求收满”通知 → 校验/分发/组响应 → arm 下一相位
  TX/RX。DMA 中断只做清标志、记录计数、`vTaskNotifyGiveFromISR`（若调用 FreeRTOS API，
  NVIC 优先级需 ≥ `configLIBRARY_MAX_SYSCALL_INTERRUPT_PRIORITY`=2，沿用现有约束）。
* 采样任务保持 1 kHz；链路任务优先级应高于采样任务（建议 6 vs 5）以便在 gap 内完成响应；
  若实测 starvation/抖动，优先调大 gap 或把最终组响应放进 DMA 完成 ISR（需评估 ISR 耗时），
  不要牺牲业务控制任务。
* `Agent_Process(now_ms)` 必须周期执行（建议链路任务循环用 5–10 ms 超时等待，每轮调用；
  或由 1 kHz 采样任务调用）。否则 6 s 会话过期逻辑失效。
* `Agent_SampleV2` 仍在 1 kHz 采样任务中调用；v1 没有组订阅，调用为空操作（`agent.c:452-492`）。
* 不要在 `Agent_PortLock` 临界区里做 CRC、COBS 或 SPI 访问。

### 4.7 错误、统计与重同步

| 事件 | 链路处理 | 是否清 v2 会话 | 计数映射（建议） |
| --- | --- | --- | --- |
| 请求槽 CRC/魔数/长度/类型/flags/seq 无效 | 丢弃，不分发；下一响应相位全 0 | 否 | `rx_overflows` 或单独端口计数（保持 v2 STATS 字段：`rx_overflows++`） |
| 内层 v2 帧非法 | 丢弃，不分发；全 0 | 否 | 同上 |
| 请求槽内 v2 命令无效/长度错 | 正常分发；回 ACK 状态 | 否 | 不计链路错（由主机 `SpiRejected` 处理） |
| CS 提前释放/半槽 | 丢弃部分数据，清 pending/分片 | 否 | `link_resets++` |
| RX overrun（LPSPI REF）/FIFO 溢出 | 丢弃本事务、flush FIFO/DMA、清 pending | 否 | `rx_overflows++` / `link_resets++` |
| TX underrun（LPSPI TEF）/响应未备好 | 输出不可信 → 主机重试；abort、清 pending | 否 | `timeouts++`（响应未就绪）/端口计数 |
| 连续失败/链路硬错误 | 进入 `ERROR`，可继续接受新 REQUEST；必要时由应用显式 `Agent_Init()` | 仅显式复位/重启 | `link_resets++` |
| `Agent_PortSubmit` 队列满 | 丢帧，返回 -1 | 否 | `dropped[channel]++` |
| 主机 6 s 无有效命令 | `Agent_Process` 自动 `reset_session` | 是（v2 原语义） | — |
| 应用检测到需要重置 | `Agent_Init()` + 重新初始化链路 | 是 | `link_resets++` |

* **默认不要因单个坏槽调用 `Agent_Init()`**：否则主机重试的 READ/WRITE 会收到 ACK status=1，
  变成不可重试的 `SpiRejected`，主机必须重新 HELLO；这与“坏槽可重试”的设计冲突。
* 只有 MCU 自身复位、明确的总线故障恢复或上层要求时才清会话；清后主机必须重新握手。
* v2 `STATS` 字段布局固定（`STATS = <11I>`，`agent_protocol.py:175-180`），端口只填值，
  不改字段顺序/宽度。
* 重同步：不以 COBS `0x00` 为边界；每个 CS 重新对齐槽边界。坏槽后不需要等某个分隔符：
  下一条合法 REQUEST 即可恢复；若主机一直重试失败，主机侧会抛错/进入 faulted，由上层处理
  （重开总线/降低档位/检查接线）。

### 4.8 轮询 / 中断 / DMA 权衡

| 方案 | 适用 | 代价/限制 |
| --- | --- | --- |
| CPU 轮询（按字节读状态/FIFO） | 仅第一次接线验证，1 MHz + split 下可临时用 | 512 B 槽在 1 MHz 每字节 8 µs；忙等会占满任务，不能与 RTOS 业务共存；4 MHz 以上不可行。不用于验收。 |
| LPSPI FIFO 中断（按水位/字节） | 低档 1 MHz 的备选；无 DMA 的小芯片 | 1 MHz 下 125 kB/s 单向，每字节/每 8 字节中断开销已可观；4 MHz 500 kB/s 不推荐；必须实测 CPU。 |
| eDMA + 完成中断/任务通知 | **推荐**（1–4 MHz 及更高） | 需要 eDMA/DMAMUX 通道、32 B 对齐静态缓冲、cache 维护；响应相位 TX 必须在 gap 内 arm 好。 |
| 从机硬件自动应答/固定 TX 缓冲 | 仅 single 模式/特殊外设 | RT1064 LPSPI 不具备“按请求内容自动应答”；需软件在 gap 内填好缓冲，不改变 §1.6 的结论。 |

RT1064 具体建议（待验证）：

* 请求相位：`LPSPI_SlaveTransferEDMA`（或非阻塞中断版）配 512 B RX 缓冲 + 零 TX 缓冲；
  CS 释放/传输完成后通知链路任务。检查 `lpspi_slave_edma_handle_t` 在 CS 提前释放时
  的 callback status，不能把未收满 512 B 的请求当完整槽。
* 响应相位：请求处理完成后，用 512 B `tx_slot` 调一次 `LPSPI_SlaveTransferEDMA`（RX 可
  丢到 dummy 512 B 缓冲）arm 好，等主机下一条 CS 的时钟；完成回调里清 pending、计数。
  不要在同一次 DMA 里试图把“未知响应”预填进 1024 B（single 的难点）。
* eDMA 缓冲与 cache：RT1064 DTCM 在 `0x20000000`（通常非缓存）、OCRAM 在 `0x20200000`
  （是否缓存取决于 MPU/启动配置）；建议 DMA 缓冲放非缓存区，或按 `SCB_CleanDCache`/
  `InvalidateDCache` 做维护。eDMA 对 DTCM/OCRAM 的访问能力与一致性需按参考手册/实测确认，
  不要假设。缓冲区静态、对齐，不放栈上。
* 不要在 DMA 完成 ISR 里跑 COBS/整帧 v2 处理；ISR 只清标志+通知。gap 默认 1 ms 足以让
  高优先级链路任务完成（若实测不够，调大 gap 而不是在 ISR 里做重活）。
* LPSPI 时钟：ZF 主机驱动设置 `CLOCK_SetMux(kCLOCK_LpspiMux, 2)`、`CLOCK_SetDiv(...,3)`，
  src=`SysPllClk/4`（`zf_driver_spi.c:604-605, 642`）；从机仍需打开该外设时钟/总线时钟，
  但不再用 `baudRate`（外部 SCK 决定移位）。具体频率上限按 RT1064 参考手册与实际时钟
  配置确认。

### 4.9 与正式 v2 会话的差距与建议扩展（**未实现，不改现有源码**）

现状：`spi_transport.py` 没有自动 HELLO、没有 CAPS/CAPS_EXT 解析、没有 boot token/build ID
校验。要让主机侧正式接入（Workbench 需要 CAPS 才能选索引、确认 build ID/boot token），
需要扩展；下面只是建议，不在本次范围：

1. **仅供原型 bring-up 的兼容策略（需 host + MCU 两侧书面确认后才用）**：主机应用先
   `xfer(0)` 发 HELLO；MCU SPI 端口按 §4.3 取第一帧 ACK 作为响应、把 CAPS 丢弃（或缓存
   但不发给主机）。之后主机在 6 s 内正常 `ping/read_value/write_value`；空闲超时后重发
   HELLO。该路径**没有 CAPS 校验**，不能用于真机索引绑定/量产；且与主机原型文档当前口径
   （`docs/SPI传输原型.md` §6.3：“`xfer(CMD_HELLO)` 不具备原串口语义，不要直接用于握手”）
   冲突，采用前必须先更新主机原型说明/测试，不能靠“碰巧 ACK 通过”当正式握手。
2. **推荐扩展：`CAPS_QUERY`**。让 SPI 构建把已定义的响应命令 `CAPS(8)` 当作一个空 payload
   的请求命令；`agent.c` 的 SPI 分支 `case 8: send_caps(seq)` 返回标准 CAPS（34 B payload，
   同 seq）。主机时序：`xfer(0)`→ACK；`xfer(8, expect=8)`→CAPS（解析 build_id/boot/flags）；
   若 CAPS bit7=1，再 `xfer(29, expect=29)`→CAPS_EXT。这样不改变 CAPS 负载/命令号/帧格式，
   与现有 `CAPS_EXT`“请求命令=响应命令”的模式一致（`serial_device.py:113-117`），只新增
   SPI 构建的 dispatch 分支；需要在 `protocol/agent-v2.txt` 增加 SPI 附录后再实现。
3. 不建议把 ACK+CAPS 塞进一个槽（违反“一槽一帧”）或让主机接受未请求的 CAPS（违反
   `_accept_frame` 的期望语义）。
4. 会话过期：主机高层需要看门狗（例如每 2 s PING，类似 `serial_device.py:281-300`），
   并在 ACK status=1 时重新 HELLO；原型不自动做。

### 4.10 主动推送（GROUP_SAMPLE / LOG_EVENT / 图像）的拉取扩展（**未实现**）

SPI 下 MCU 不能主动发；若正式网关仍想用 v2 的组采样/Watch，需要把“推送”改成“主机拉取”：

* 建议新增 SPI 专用请求命令（例如候选未占用命令号 `CMD_SPI_POLL = 24`；30/31 已被传输
  回退设计的 `LINK_CAPS/LINK_SET` 讨论占用，**最终号待 protocol 分配**）：
  请求空 payload；MCU 每次返回队列中的**一条**待发帧（`GROUP_SAMPLE(11)` /
  `LOG_EVENT(20)` 等，保留其原始 v2 seq，如样本 seq）或 ACK OK（空队列）。主机用新方法
  `poll()` 循环拉取，不能沿用 `_attempt` 对“内层 seq == 槽 seq”的强校验（样本帧的 seq 是
  样本序号，不是 poll seq）；也不能把 poll 的 ACK 与样本混为同一语义。
* v1 的建议更简单：**不做组采样**，用主机逐变量 `read_value` 轮询（§3.2、§3.4）。它的局限：
  同一轮内各变量不是同一时刻采样、没有 MCU 微秒时间戳、没有跨变量原子性；Watch 显示与
  低速短录可以用，VOFA 多通道同步波形/高速采样不适用。
* 若未来解禁 LOG/图像，同样要走 PULL 或专门的块协议；v1 明确关闭，且 `LOG_SET` 等
  请求本身也不能在 v1 产生推送。

---

## 5. RT1064 / LPSPI 移植清单

### 5.1 现状与可参考的驱动

* **现有逐飞 `zf_driver_spi` 是主机实现**：`spi_init()` 调 `LPSPI_MasterInit` 并置主机
  PCS/波特率（`libraries/zf_driver/zf_driver_spi.c:582-650`）；发送走
  `LPSPI_MasterTransferBlocking`（同文件 `:113-141`）。**不能直接复用为从机**，也不要把
  `spi_init` 配置成“从机模式”。应在新的平台端口里直接调用 SDK 的从机接口。
* SDK 具备 LPSPI 从机能力（未验证）：
  - `LPSPI_SlaveGetDefaultConfig` / `LPSPI_SlaveInit`（`libraries/sdk/drives/fsl_lpspi.h:460-475`）；
  - `LPSPI_SlaveTransferNonBlocking`（`fsl_lpspi.h:1112`）；
  - eDMA：`LPSPI_SlaveTransferCreateHandleEDMA` / `LPSPI_SlaveTransferEDMA`
    （`libraries/sdk/drives/fsl_lpspi_edma.h:247, 271`）。
  E18 工程当前是否已编译 `fsl_lpspi.c`/`fsl_lpspi_edma.c` 以及 eDMA 驱动，需在新建 SPI
  目标时核对源文件清单；不要改现有 E18 目标来“顺手启用”。
* `fsl_lpspi.c` 的从机路径、CS 提前释放行为、EDMA callback status 均未在 E18 上实测；
  首版必须用逻辑分析仪 + 逐字节对比验证。

### 5.2 实例与引脚（仅候选，**必须按板子核对**）

逐飞驱动列出的 LPSPI 引脚候选（`zf_driver_spi.h:43-95`）：

| 实例 | SCK | MOSI | MISO | CS0（PCS0） |
| --- | --- | --- | --- | --- |
| LPSPI1 | D12 (`GPIO_SD_B0_00`) | D14 (`SD_B0_02`) | D15 (`SD_B0_03`) | D13 (`SD_B0_01`) |
| LPSPI3 | B0 (`AD_B0_00`) 或 B31 (`AD_B1_15`) | B1 (`AD_B0_01`) 或 B30 (`AD_B1_14`) | B2 (`AD_B0_02`) 或 B29 (`AD_B1_13`) | B3 (`AD_B0_03`) 或 B28 (`AD_B1_12`) |
| LPSPI4 | C3 (`B0_03`) 或 C23 (`B1_07`) | C2 (`B0_02`) 或 C22 (`B1_06`) | C1 (`B0_01`) 或 C21 (`B1_05`) | C0 (`B0_00`) 或 C20 (`B1_04`)；另有 CS1 C19、CS2 C18、CS3 C27 |

* 这是驱动**支持**的映射，不是 E18 板上的可用性结论。当前 `E18/user/src` 与 `E18/code`
  没有 `spi_init` 调用；但库里有 IMU/编码器/屏幕等 SPI 设备，实际底板/车上的接线未知。
  **必须核对 E18 原理图/排针和 OrangePi 4 Pro 的 SPI3 引脚、电平、共地**；不要凭枚举猜。
* 从机必须使用硬件片选输入（所选实例的 PCS0），由 OrangePi 的 CS 驱动；不要用普通 GPIO
  模拟 CS 后再靠轮询，除非已验证不会丢时钟/毛刺。确保所选引脚没有被 USB/调试串口/LED
  或已接外设占用；`debug_init()` 的调试 UART 引脚也要避开。
* 线长/上拉/信号完整性：20 MHz 需要额外评估；首版从 1 MHz（low）开始。
* 若要保留现有 USB CDC 作为对照，SPI 构建应使用单独构建目标/宏（T2 建议的 `AGENT_LINK`
  尚未实现），不能在同一固件同时初始化 USB 与 SPI 两个物理链路（T2 约束：
  `docs/下一阶段实施计划与香橙派部署审计.md:175`）。

### 5.3 其他芯片的替换点

保持通用槽/状态机/COBS 边界和 v2 核心，只替换平台端口：

1. SPI 从机外设：mode 0、8-bit、MSB-first、硬件 PCS/CS 输入；能连续收/发 512 B。
2. 时钟与引脚：从机外设时钟使能、PCS 极性/延迟；引脚复用与电平。
3. 接收/发送机制：DMA 或 FIFO+中断；至少能在默认 1 ms gap 内完成一次响应准备；
   若芯片只能轮询，仅适合 1 MHz 以下/实验，不能冒充 4 MHz 档。
4. 时间基准：单调 µs 时钟给 `Agent_LogPortTimeUs`（若 LOG 关闭可不需）、boot token；
   build ID 来源。
5. RAM 窗口/对齐/字节序：实现 `Agent_PortMemoryAllowed`，与主机白名单一致；目标端序
   按 CAPS 声明（RT1064 小端）。
6. 临界区/队列：保护响应队列与共享状态；从 ISR 调用的 API 使用 FromISR 变体与允许的
   中断优先级。
7. 无 USB CDC 的启动：见 §5.4；去掉对 `app_usb_*`/`wake_cdc_port` 的依赖。
8. 主机侧只需替换 `SpiBackend`；`SpiTransport` 槽层与 v2 适配保持不变。SPI 按总线+CS
   去重（不是按串口路径）；目前尚未接入设备服务。

若目标芯片没有 SPI 从机（只有主机）、或没有硬件 CS、或不支持 8-bit 帧/固定槽所需缓冲，
不应套用本规格：可考虑 UART 回退，或把该芯片改为主机——但那会改变“Edge 主机、MCU 从机”
的角色与主机原型，需重新设计，不在本文范围。

### 5.4 无 USB CDC 时的初始化顺序（RT1064 建议，未实现）

当前 `main()` 的顺序是：时钟/调试/GPIO → `Agent_Init()` → `Agent_RestoreParameters()` →
`app_usb_init()` + `Agent_PortStart()` → 创建 led/usb/dsp 任务 → 调度器
（`E18/user/src/main.c:138-187`）。SPI 构建应改为（函数名为建议）：

```
clock_init(SYSTEM_CLOCK_600M);
debug_init();                       // 可选；确认调试 UART 不占用所选 LPSPI 引脚
gpio_init(...);                     // 板级 LED/需要的 GPIO
// DWT CYCCNT 使能：Agent_LogPortTimeUs / boot token 的时间基准
Agent_Init();                       // v2 核心；会话未激活；不要在这里启动 USB
#if AGENT_ENABLE_PARAM_FLASH        // v1 SPI profile 建议为 0；若启用：在业务默认值后、任务前
Agent_RestoreParameters();
#endif
// 不调用 app_usb_init()、usb_cdc_init()、app_usb_set_rx_task()、wake_cdc_port()
// 不调用 Agent_PortStart()（它会创建依赖 USB 的 tx_task）
if (!Agent_RT1064_SPI_Init())       // 建议：建响应队列/锁 → 引脚复用 → LPSPI 从机 mode0
{                                   //       → eDMA/NVIC → arm 首个 RX → 建 sample(1kHz)
    fatal_blink();                  //       任务 + SPI 链路任务(优先级 6，高于 sample 5)
}
// 创建 led/dsp 等业务任务（与 USB 构建相同）；不要创建 usb_task
vTaskStartScheduler();
```

* `Agent_RT1064_SPI_Init` 内部顺序：静态缓冲/队列清零 → 引脚复用 → LPSPI 从机初始化
  （mode 0、8 bit、MSB、PCS0 低有效、PCS 输出数据配置）→ eDMA/DMAMUX + NVIC 优先级 →
  arm 请求相位 RX → 建任务。尽量在 `vTaskStartScheduler()` 前把 RX arm 好；主机最早
  什么时候拉 CS 不可控（原型无 ready GPIO），若在 MCU 就绪前到达，主机会得到坏槽并重试。
* 现有 `agent.c` 在 `HELLO` 前不激活会话；MCU 启动后应等主机建立会话（按 §4.9 的兼容
  策略或正式引导），不要在端口里伪造“永远激活”。`Agent_Process` 由链路任务周期调用；
  `Agent_SampleV2` 由 1 kHz 采样任务调用（无组时空转）。
* `Agent_PortIdentity`：沿用 RT1064 的 DWT/tick boot token 与 `smartcar_build_id`；
  `big_endian=0`。
* 去掉 USB 依赖时注意：链接清单里不要拉入 `app_usb.c`/`zf_driver_usb_cdc.c` 的初始化；
  `check_link/CanReceive/RxOverflow` 是 USB 应用辅助，SPI 不需要。
* 以上只是顺序建议；当前仓库没有这个 `main`、没有 `AGENT_LINK` 宏、没有 SPI 端口文件。

### 5.5 OrangePi（主机侧）当前状态与启用条件（**未验证/本轮不动板子**）

来自 2026-12-16 lead 的只读核对；同样的板端事实也记录在
[`docs/SPI传输原型.md`](../SPI传输原型.md) §2.1（本文件仅转述，勿当作已实测）：

* 主机 `orangepi4pro`：Ubuntu 22.04.5 LTS，内核 `6.6.98-sun60iw2` aarch64
  （`_local/orangepi/board-state-before.txt:1-8`）。系统带 Python 3.10.12；Edge 部署另用
  `/opt/smartcar-debug/venv` 的 Python 3.12（`_local/orangepi/README-R1.md`）。
* `CONFIG_SPI_SPIDEV=y`；`spi@2543000` 下有 `spidev@0`、`spidev@1` 节点；overlay
  `sun60i-a733-spi3-cs0-cs1-spidev.dtbo` 已安装但**未启用**；`/boot/orangepiEnv.txt`
  当前没有 `overlays` 行；`/dev/spidev*` **当前不存在**。
* SPI 控制器 `spi0.0` 接的是 **spi-nor 启动 NOR**（2540000）——**不要打开/占用**，它不是
  给调试用的；`/dev/spidev0.0` 当前并不存在，启用 overlay 后也不要为调试去打开 spi0 对应
  的节点；误用可能与启动 Flash 冲突。主机原型的默认 `bus=0, device=0` **不是**板端推荐值。
* 因此今天只能用 `tests/test_spi_transport.py` 的 fake 后端；真机路径要等维护窗口：
  启用 SPI3 overlay → 重启 → 核对 `/dev/spidev*`（预期出现 SPI3 的 `spidev3.0/3.1`，
  以实际枚举为准）→ 确认设备节点权限/用户组 → 确认 `spidev` Python 模块可用
  （`SpidevBackend` 延迟 import；缺失时报可操作的错误）→ 先用 1 MHz、mode 0、8-bit
  接真实从机。**本轮不改 `/boot`、不重启、不宣称 SPI 可用**；这些事实需在启用后复验。
* 主机侧 `SpiConfig(bus, device, speed_hz, mode=0, bits_per_word=8, timeout_s,
  retries, turnaround_mode="split", turnaround_gap_s=0.001)`；`device` 就是 CS 号；
  `config_for_profile()` 只设速度/超时/重试。
* 权限：目前只有 `orangepi`、`smartcar` 的 dialout 组信息；spi 设备组/udev 规则未确认。

---

## 6. 验收矩阵与未验证清单

> 状态说明：**已做**仅指主机离线单元测试与本文件中的计算/检查；**待做**需要 MCU 固件、
> 真机或真实 overlay。所有“真机”项当前均未验证。

### 6.1 离线/模拟

| 项 | 内容 | 状态 |
| --- | --- | --- |
| 主机槽/CRC 单测 | 42 个测试方法 / 103 个 subTest：CRC 已知向量、槽编码/解码/拒绝、配置/档位、spidev 伪模块、生命周期、命令语义、重试/超时/硬超时、分片/CONTINUE | **已做**：`tests/test_spi_transport.py`，42 项通过（2026-12-16，本机 Python） |
| 主机 fake 后端 | 独立参考实现对比主机槽编解码；split/single 两种时序；bad CRC/坏 seq/超时/分片 | **已做**（fake，不是硬件） |
| 黄金向量 | 本文 §2.5 由实际 `encode_slot` 生成并 `decode_slot` 校验 | **已做**（计算） |
| MCU 槽编解码/状态机单测 | 目标板无关的 C 单测：编码/解码/CRC 黄金向量、状态机、CONTINUE、错误路径 | **待做**（无 MCU 代码） |
| MCU ↔ 主机 loopback | 真实 LPSPI 从机 + OrangePi 主机（或 MCU 自环/逻辑分析仪） | **待做** |

**建议 bring-up 顺序**（不要跳过前两步就接业务/写参数）：① 只验证物理层：主机发槽，
逻辑分析仪/MCU 抓 512 B 请求并按 §2.1/§2.2 校验 CRC，确认 mode 0、8-bit、MSB、CS 宽度与
两相位顺序；② 实现最小从机：按 §4.9 的会话兼容策略先建立会话，再让 PING 返回 ACK OK，
主机 `ping()` 通过（未建立会话时 `agent.c` 回 status=1，见 §4.4）；③ `read_value` 读无害测试变量（对照索引/地址，避免业务副作用）；④ 对无害
测试变量做 `write_value`（ACK + 读回比对）；⑤ 注入坏 CRC、短 CS、超时、`close()/open()`、
MCU 复位，确认重试/重同步/重握手；⑥ 再按修正档位跑 60 s 与 10 min 长稳。每一步都保留
原始计数器/波形证据；② 通过之前不要宣称 SPI 链路可用。

### 6.2 回环、坏 CRC 与重同步

| 场景 | 期望 | 状态 |
| --- | --- | --- |
| 请求槽 CRC 错（改一字节/改 CRC） | MCU 不执行（LED/变量/写读回均可验证）；响应全 0 或坏帧；主机 `SpiFramingError(kind="crc")`，换新 seq 重试成功 | 待做 |
| 响应槽 CRC 错（人为改 MISO 数据） | 主机 `crc_errors++`，换新 seq 重试；MCU 只执行一次/每个合法 REQUEST 一次；RAM 写幂等 | 待做 |
| 槽魔数/版本/type/flags/reserved/长度非法 | 主机 `bad_frames`/对应计数并重试；MCU 不崩溃、不分发 | 待做 |
| CS 中途释放/毛刺/短事务 | 从机丢弃半槽，不发坏响应；主机重试；无副作用 | 待做 |
| RX overrun / 主机停读后恢复 | 从机不把错位/缺字节流当请求；进入 ERROR 后下一条合法 REQUEST 恢复；主机重试成功 | 待做 |
| 重复/旧 seq、CONTINUE 无 MORE、MORE 超 4 片 | 从机不重复执行；主机拒绝并重试（新 REQUEST）；从机不越界 | 待做 |
| 写后读回不一致（业务同时改值） | 主机 `SpiVerifyError`，`verify_errors++`，不重试 | 主机逻辑已做（fake）；SPI 真机待做 |

### 6.3 超时、主机重启与 MCU 重启

| 场景 | 期望 | 状态 |
| --- | --- | --- |
| 后端主动 `TimeoutError` | 主机重试（最多 `retries=2`，换 seq）；用尽后失败、传输仍可继续用 | 主机单测已做；真机待做 |
| 主机硬超时（后端 `xfer` 阻塞） | `faulted=True`、`ready=False`、不重试；`close()+open()` 后从 seq=1 恢复 | 主机单测已做；真机待做 |
| 从机响应超过 gap（未备好） | 响应相位全 0 → 主机成帧错误 → 新 seq 重试；调大 gap/降速后可恢复 | 待做 |
| 主机 `close()/open()`（seq 重置） | 从机接受重复/更小 seq；无旧 pending 泄漏；READ/WRITE 正常 | 待做 |
| MCU 复位/重新上电 | boot token 变化；旧会话失效；重新 HELLO→CAPS 后恢复；主机不得用旧索引绑新固件 | 待做（依赖 §4.9 扩展） |
| MCU 6 s 无命令 | 会话过期；下条命令 ACK status=1；主机重新 HELLO 后恢复 | 待做（依赖完整引导） |

### 6.4 吞吐、延迟与短录

| 场景 | 采集证据 | 状态 |
| --- | --- | --- |
| `low` 1 MHz：≤7 或 8 个变量 / 100 ms 连续 60 s | 实际交换/s、超时/重试/CRC 错计数、缺口、P50/P95 往返、MCU/主机 CPU | 待做 |
| `medium` 4 MHz：按 §3.4 修正后的档位（如 11 个/50 ms 或 16 个/100 ms）连续 60–120 s | 同上；记录实际 gap 与是否稳定 | 待做 |
| 10 min 持续 READ 轮询 | 重试/丢帧/温度/CPU/内存峰值 | 待做（T2 计划项） |
| 短录 30 s/60 s（PC 侧保存） | 样本数、缺口、时间戳来源（主机到达时间） | 待做（Watch/录制尚未接入 SPI） |
| 5/10/20 MHz split/single | 逻辑分析仪 SCK/CS；误码率；从机 CPU；是否稳定 | 待做；**不能**先写成支持 |
| 32×4 B@1 kHz、图像 30 FPS | 仅按 §3.5 条件做可行性评估；当前关闭，不作为 v1 验收 | 待做/不承诺 |

### 6.5 未实现/未验证清单（交付时必须保留）

* **MCU 固件**：无任何 SPI 从机代码；无 LPSPI 从机初始化、无 eDMA/IRQ、无 `AGENT_LINK`、
  无 `Agent_RT1064_SPI_Init`；所有 MCU 验收项未做。
* **主机原型**：未接入 Workbench/设备服务/TOML/CLI/Edge；无设备发现与按总线+CS 去重；
  无自动 HELLO、CAPS/CAPS_EXT、keepalive；无 GROUP_SET/GROUP_SAMPLE、READ 轮询 Watch、
  短录/长录/VOFA/LOG/PERSIST/IMAGE；`SpiProfile` 不被传输层或上层强制；无并发/多客户端。
* **协议**：无 `LINK_CAPS`/预算协商；`CAPS_QUERY`、`SPI_POLL` 等仅为建议，尚未写入
  `protocol/agent-v2.txt`；`docs/porting/README.md` 与 T2 计划仍将 SPI 列为未实现。
* **板端**：`/dev/spidev*` 不存在；SPI3 overlay 未启用、未重启；spi0 是启动 NOR 不可用；
  未核对 OrangePi SPI3 排针/电平/E18 引脚/共地；未确认 `spidev` Python 模块与权限。
* **时序/性能**：split 最小稳定 gap、RT1064 响应就绪时间、single 可行性、5/10/20 MHz、
  信号完整性、DMA/cache/优先级、10 min 持续、P95 延迟、CPU 峰值均未实测。
* **安全/副作用**：CRC16 仅检错；无鉴权（与 USB CDC 本地口同一信任边界）；WRITE 自动重试
  在 ACK 丢失时可能二次写入；PERSIST/LOG/图像在 v1 关闭；主机的 `read_value` 不做 RT1064
  地址窗口预检，由 MCU `Agent_PortMemoryAllowed` 拒绝（ACK status=6）。
* **文档状态**：本文只新增 `docs/porting/spi-mcu-port.md`，不修改 `docs/porting/README.md`、
  T2 计划、协议文档或任何源码；是否把 SPI 登记为“有主机原型、无 MCU 实现”由 lead 汇总。

---

## 7. 参考与证据索引

**主机原型**

* [`gateway/smartcar_debug/spi_transport.py`](../../gateway/smartcar_debug/spi_transport.py)
  - `:49-77` 槽常量/前缀布局；`:84-105` CRC16；`:211-226` `encode_slot`；`:229-271` `decode_slot`；
  - `:278-345` `SpiConfig`（含 `turnaround_mode/gap`，split 默认）；`:348-419` `SpiProfile`、两档常量、`SPI_DISABLED_FEATURES`；
  - `:444-538` `SpiBackend`/`SpidevBackend`（512/1024 B `xfer2`）；
  - `:582-620` 原始 v2 帧适配与应答核对；`:770-813` ping/read/write（写后读回）；
  - `:859-946` 重试/CONTINUE 重组/序号校验；`:948-986` split/single `_exchange`；`:988-1025` 硬超时/faulted。
* [`tests/test_spi_transport.py`](../../tests/test_spi_transport.py)：42 个测试方法 / 103 个 `subTest`
  离线回归（fake 从机/后端；`:44-81` 独立 CRC/槽参考实现；`:144+` `FakeSpiSlave`）。
* [`docs/SPI传输原型.md`](../SPI传输原型.md)：主机原型说明（槽/时序/重试/能力常量/板端事实/
  未实现清单均已落盘）；本文件与它按同一 `spi_transport.py` 对齐。
* [`docs/传输回退与能力降级设计.md`](../传输回退与能力降级设计.md)：传输回退总设计（USB/UART/
  SPI 选择、能力门控、预算与分阶段）；其 SPI 一节引用本文件及 §3.4 的档位核算。

**v2 核心/协议**

* [`gateway/smartcar_debug/agent_protocol.py`](../../gateway/smartcar_debug/agent_protocol.py)：`:11-14` 版本/长度；
  `:175-200` 结构/命令；`:202-220` `build_frame/parse_frame`。
* [`gateway/smartcar_debug/serial_device.py`](../../gateway/smartcar_debug/serial_device.py)：`:97-117` HELLO→CAPS/CAPS_EXT；
  `:199-216` 命令/序号；`:281-300` keepalive；`:309-348` 组配置（SPI v1 不用）。
* [`protocol/agent-v2.txt`](../../protocol/agent-v2.txt)：v2 线协议（SPI 附录未加入）。
* [`E18/code/core/agent.c`](../../E18/code/core/agent.c)：`:10-20` 帧上限；`:332-348` CAPS；`:494-526` 分发/HELLO；
  `:527-532` 未激活 ACK status=1；`:589-601` 图像；`:683-690` 6 s 会话；`:692-696` `Agent_Poll`。
* [`E18/code/port/rt1064/agent_port.c`](../../E18/code/port/rt1064/agent_port.c)：`:19-25` USB 队列常量；`:217-324` USB `tx_task`；
  `:326-355` USB 初始化；`:357-367` 身份；`:420-455` `Agent_PortSubmit`。

**移植/计划/板端**

* [`docs/porting/README.md`](README.md)：`:11` 当前 SPI 未实现；`:35-53` 端口接口；`:179-196` 接入通道约束；
  `:261-276` 新平台模板。
* [`docs/porting/rt1064.txt`](rt1064.txt)：`:7-27` 平台端口；`:45-56` 队列/优先级；`:50-52` 内存窗口。
* `docs/下一阶段实施计划与香橙派部署审计.md`：`:162-179` 多接入/单链路约束；
  `:204-209` T2 SPI 前置检查/独立试验/时序/合入门槛；`:190-202` 串口预算（对照）。
* [`docs/porting/orangepi.txt`](orangepi.txt)、[`orangepi-deploy-checklist.md`](orangepi-deploy-checklist.md)：
  OrangePi 部署背景；SPI3 overlay/设备节点状态为 2026-12-16 lead 只读核对（未落盘）。
* `_local/orangepi/board-state-before.txt`（gitignored）：主机名/内核/系统 Python；`_local/orangepi/README-R1.md`：Edge venv。
* [`E18/user/src/main.c`](../../E18/user/src/main.c)：`:138-187` 当前 USB 初始化顺序。
* [`libraries/sdk/drives/fsl_lpspi.h`](../../libraries/sdk/drives/fsl_lpspi.h)：`:460-475` 从机配置/初始化；`:1112` 从机中断传输；
  [`fsl_lpspi_edma.h`](../../libraries/sdk/drives/fsl_lpspi_edma.h)：`:247, 271` 从机 eDMA。
* [`libraries/zf_driver/zf_driver_spi.c`](../../libraries/zf_driver/zf_driver_spi.c)：`:582-650` 现有主机初始化；
  [`zf_driver_spi.h`](../../libraries/zf_driver/zf_driver_spi.h)：`:43-95` 引脚候选枚举。
