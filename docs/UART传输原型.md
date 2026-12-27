> **历史原型**  本文记录早期 UART 方案。1.3.0 的 UART 实现在 COBS 编码前追加 CRC16，两种线格式不兼容。接入新硬件请按 [MCU 链路指南](porting/mcu-links.md) 操作。

# UART 回退传输原型（SLIP + 8B 链路头 + CRC-16/CCITT-FALSE）

> **状态：原型（prototype）/ 未接 Workbench / 未在 E18 验证。**
>
> - 本文描述的是主机侧**可测试原型**，不是生产协议、不是上线或验收结论。
> - 仅新增 3 个文件：`gateway/smartcar_debug/uart_transport.py`、`tests/test_uart_transport.py`、本文。未改现有源码/测试/前端/VS Code/E18，未改 `protocol/agent-v2.txt`，未新增 HTTP 路由，未 Git commit。
> - 未打开真实串口、未连真车。所有测试使用内存假串口；文中的尺寸/上限均为**脚本复算或内存测试**，不是 E18/真实 UART 的带宽、时延或稳定性实测。
> - 2026-12-16 本轮 lead 仲裁：UART 原型唯一线格式为 **SLIP + 8B 链路头 + CRC-16/CCITT-FALSE**；link payload 原样承载现有 COBS v2 帧（含尾部 `0x00`）；默认 `max_payload=512`；无链路 ACK/重传，无 `LINK_CAPS`/`LINK_SET`；UART 本轮明确关闭 image（`AGENT_ENABLE_IMAGE=0`），即使 512 字节能装下 489B 的 COBS `IMAGE_CHUNK`。
> - 本轮不采用也不实现 `COBS(raw || crc) || 0x00`、`LINK_CAPS(30)`、`LINK_SET(31)`、`HELLO` 链路协商。若未来要改成那类生产方案，需另立设计并同步主机、MCU 与 `protocol/agent-v2.txt`；不能与本原型混称为同一格式。

---

## 1. 交付物与范围

| 文件 | 内容 |
| --- | --- |
| [`gateway/smartcar_debug/uart_transport.py`](../gateway/smartcar_debug/uart_transport.py) | 帧封装/解析、SLIP、CRC16、`UartTransport`、`state()`、能力建议常量/函数 |
| [`tests/test_uart_transport.py`](../tests/test_uart_transport.py) | 43 个 `unittest` 用例；内存 fake serial，无真实串口、无 pyserial 依赖、无 Workbench/E18 |
| [`docs/UART传输原型.md`](UART传输原型.md) | 本文：线格式、API、测试证据、未覆盖项 |

**目标（已做）**

1. UART 帧封装：SLIP 转义 + 帧头/类型/长度/序号/CRC16；支持任意字节流分片、粘包、坏 CRC 丢弃计数、最大帧长、序号回绕。
2. `UartTransport`：`open/close/read/write`、发送完成/超时、线程安全、`state()` 快照；串口对象可注入；不调用 `wake_cdc_port`，不碰 DTR/RTS，不硬编码 RT1064 或端口名。
3. 能力降级建议接口/常量：供后续 `transport_caps` 参考（低速默认关闭 image、高率 VOFA、长录、LOG 洪泛；保留基础 Watch/读值/短录/带 ACK 写）。
4. 内存 fake pipe 覆盖分片、粘包、坏 CRC、背压、关闭等行为。
5. 本文明确标注“原型 / 未接 Workbench / 未在 E18 验证”。

**非目标（未做）**

- 不改 `serial_device.py`/`agent_protocol.py`/`workbench.py`/`app.py`/前端/VS Code/E18；不接 Workbench 设备服务；不写 `transport_caps` 到接口或数据库。
- 不实现固件侧 C 编解码、不实现链路协商、ACK/重传/去重、应用层分片、硬件流控/RS485、真机测试。
- 不承诺 UART 能达到 1 kHz、高率 VOFA、图像、长录或 LOG 洪泛；相关阈值只是**未实测建议值**。

---

## 2. 线格式

### 2.1 SLIP 封装

每帧在发送时做 SLIP 转义，并且**仅在帧尾追加一个 `END`**；不使用 `0x00` 作为分隔符，不添加前导 `END`。

| 名称 | 值 | 说明 |
| --- | --- | --- |
| `SLIP_END` | `0xC0` | 帧结束/定界 |
| `SLIP_ESC` | `0xDB` | 转义引导 |
| `SLIP_ESC_END` | `0xDC` | 原字节 `0xC0` 编码为 `DB DC` |
| `SLIP_ESC_ESC` | `0xDD` | 原字节 `0xDB` 编码为 `DB DD` |

- 接收端以 `END` 为帧边界，对任意分片/粘包做增量缓冲；连续 `END` 之间为空帧，直接忽略，不报错。
- `ESC` 后只允许 `DC` 或 `DD`；其他情况整帧丢弃并计 `bad_escape`。`ESC` 紧邻 `END`（悬空转义）同样计 `bad_escape` 并丢弃。
- 只有收到 `END` 才尝试交付；未以 `END` 结束的残留缓冲在 `reset()`（传输层 `open()` 会调用）时丢弃。
- 不把 `0x00` 当分隔符，因此 payload 里的 `0x00` 会被正常转义/还原，不需要 COBS 的零字节语义。

### 2.2 未转义原始帧（SLIP 解码后的 `raw`）

所有多字节整数为**小端（LE）**：

| 偏移 | 长度 | 字段 | 说明 |
| --- | --- | --- | --- |
| 0 | 2 | `magic` | 固定 `A5 5A` |
| 2 | 1 | `version` | 固定 `0x01` |
| 3 | 1 | `frame_type` | 应用自定义 u8；默认 `0`，原型不解释业务值。**本轮 UART v2 集成 profile 约定只用 `0`**（表示 payload 是一个 v2 COBS 帧）；通用链路/测试允许任意 u8，勿混淆（见 §2.2 末与 §7.2 第 9 条） |
| 4 | 2 | `sequence` | 链路层序号 u16 LE，`0..65535` 回绕 |
| 6 | 2 | `payload_len` | **仅 payload 字节数**（不含 8B 头、不含 CRC）；u16 LE |
| 8 | N | `payload` | 完全不透明；约定承载 COBS v2 帧（含尾 `0x00`） |
| 8+N | 2 | `crc` | CRC-16/CCITT-FALSE 的 u16 **小端** |

```text
raw = A5 5A | 01 | type | seq(2,LE) | len(2,LE) | payload(N) | crc(2,LE)
      \___________ CRC 覆盖范围：字节 0 .. 8+N-1（含头与载荷，不含 CRC 自身）___________/
wire = SLIP_escape(raw) || C0
```

**CRC-16/CCITT-FALSE 参数（明确算法）**

| 参数 | 值 |
| --- | --- |
| 多项式 poly | `0x1021` |
| 初值 init | `0xFFFF` |
| 输入反射 refin | `false` |
| 输出反射 refout | `false` |
| 输出异或 xorout | `0x0000` |
| 标准检查值 `"123456789"` | `0x29B1` |
| 覆盖范围 | `raw[0 : 8+N]`（magic 到 payload 末尾，不含 CRC、不含 SLIP 转义/END） |
| 存放方式 | 2 字节小端，位于 raw 末尾 |

实现是逐位参考实现（`crc16_ccitt_false`），便于对照，不是吞吐优化实现。

**参考向量**（可用于 MCU 交叉核对；由当前实现计算）：

- `sequence=7`、`frame_type=3`、`payload = 00 C0 DB DC DD 01`（6 字节）
- `raw = a55a01030700060000c0dbdcdd015229`
- `crc = 0x2952`（raw 末尾 `52 29`）
- `wire = a55a01030700060000dbdcdbdddcdd015229c0`

> `frame_type` 口径：本模块的通用链路层把 `frame_type` 当作不透明 u8（`0..255`，默认 `0`），测试/参考向量用 `3` 只是为了覆盖非零标签与转义。**本轮 UART v2 集成 profile 约定只用 `frame_type=0`**（payload 必须是一个 COBS v2 帧）；MCU 侧规格对非 0 可整帧丢弃并计 `bad_type`，主机接入 v2 时调用 `write(payload)` 不要传非 0。不要把通用链路测试向量当成 v2 profile 接受非 0 的承诺。

### 2.3 长度上限

| 常量/参数 | 默认 | 说明 |
| --- | --- | --- |
| `DEFAULT_MAX_PAYLOAD` / `max_payload` | **512** | 构造参数可配（0..65535），编码器、解码器、`state()` 使用同一值 |
| `FRAME_OVERHEAD` | 10 | `FRAME_HEADER_SIZE(8) + FRAME_CRC_SIZE(2)` |
| `MAX_RAW_FRAME_SIZE` | **522** | `10 + 512`；解码缓冲超过它即判 `too_large` |
| `MAX_ENCODED_FRAME_SIZE` | **1045** | 最坏 `2*522 + 1`；实际编码长度取决于特殊字节数量 |

- 接收端在缓冲到 8B 头时即检查 magic/version 和声明的 `payload_len`：非法头计 `bad_header`，声明超限计 `too_large`，随后丢弃到下一个 `END`，避免伪造长度撑大缓冲。
- 声明长度合法但实际 raw 超出 `10 + max_payload` 时也计 `too_large`；长度不匹配（短帧、少字节、多字节）计 `bad_length`；CRC 不符计 `bad_crc`。
- 编码端 payload 超限抛 `UartFrameTooLarge`（`UartFrameError(ValueError)` 子类，`except ValueError` 可捕获），不会发出半帧。
- `max_payload` 是**链路能力配置**：本轮无带内协商，主机与 MCU 必须靠配置/规格对齐；超限在主机 `write()` 抛 `UartFrameTooLarge`、MCU 侧应拒收/计 `too_large`。

> 默认值历史：最初草案为 480；2026-12-16 发现现有 36 条/片 `LOG_SET` 的 COBS 帧为 484/485B，经 lead 仲裁改为 **512**（保持 `configure_logs` 的 36 条/片不变）。512 是链路预算/兼容性选择，不是 E18 实测带宽结论。

### 2.4 序号语义

- 链路层 `sequence` 是 u16 观测/对账序号，**不是**现有 v2 业务帧头里的 seq；v2 帧（含其 seq）整体放在 payload 内，原型不解析。
- 自动分配从构造参数 `initial_sequence`（默认 0）开始，每次自动写后 +1，`0xFFFF` 后回绕到 0；`SequenceCounter` 可单独使用。
- `write(..., sequence=X)` 允许显式指定（`0..0xFFFF`），**不推进**自动计数器；显式序号不保证唯一，由调用方负责。
- 自动序号在取得 TX 独占权、真正编码前分配；被后端拒绝的写也会消耗一个序号，下次成功写使用后续序号（不重用来掩盖失败）。
- 原型**没有** ACK、重传、去重、应用分片或按序号重组。序号只用于日志/测试/未来上层对账。

### 2.5 坏帧丢弃与计数

`state()["errors"]` 中的错误键始终存在（`UART_ERROR_KEYS`）：

| 键 | 触发 | 行为 |
| --- | --- | --- |
| `bad_crc` | CRC 校验失败 | 整帧丢弃，继续等到下一个 `END` |
| `bad_length` | raw 过短、声明长度与实际长度不符 | 整帧丢弃 |
| `bad_header` | magic 非 `A5 5A`、version 非 1 | 丢弃到下一个 `END` |
| `bad_escape` | 非法转义序列、`ESC` 紧邻 `END` | 丢弃到下一个 `END` |
| `too_large` | 声明 payload 长度 > `max_payload`，或 raw 超出 `10+max_payload` | 丢弃到下一个 `END`，不无限缓冲 |
| `rx_dropped` | 解码后 RX 队列已满（drop-oldest） | 丢最旧帧，保留最新帧 |
| `send_timeouts` | 写超时总数（含背压等待与后端传输超时） | 抛出 `UartSendTimeout` |
| `backpressure_timeouts` | `send_timeouts` 中因等待 TX 槽位/前一个写者而超时的子集 | 抛出 `UartSendTimeout` |
| `write_errors` | 后端写抛非超时异常 | 抛出 `UartWriteError` |
| `read_errors` | 接收线程遇到后端异常 | `online=false`，`read()` 抛 `UartReadError` |
| `open_errors` | 后端创建/打开失败 | 抛出 `UartOpenError` |
| `close_errors` | 后端 `close()` 抛异常（`close()` 仍尽量完成清理） | 记录，不向外抛 |
| `last_error` | 最近一次传输层错误的文本；成功 `open()` 时清空 | `str | null` |

解码器计数（`bad_*`、`too_large`、`rx_bytes`、`frames`）与传输层计数（其余）都是**实例生命周期内累计**，跨 open/close 保留；`last_error` 仅成功 open 清空。`state()` 每次返回独立副本。

---

## 3. 与现有 v2 / COBS 的衔接

**约定（lead 仲裁，本轮）**：`UartTransport.write(payload)` 把 `payload` 当作完全不透明字节。上层把现有 `agent_protocol.build_frame(...)` 产生的 **COBS v2 帧（含尾部 `0x00`）原样**作为 link payload；接收端 `read().payload` 即这段字节，再由上层喂现有 `CobsDecoder`。链路层不做 COBS 二次编码/解码，也不解析 v2 头。

```text
v2 payload (<=480B)
   └─ build_frame (v2 头 6B + payload → COBS → 尾 0x00)  = COBS frame (≤489B)
        └─ UartTransport.write(cobs_frame) → SLIP link payload 原样承载（≤512B）
             → SLIP 转义 + 8B link 头 + CRC16 → 串口
接收：SLIP 解码 → link payload 原样 → 上层 CobsDecoder → v2 Frame
```

**为什么默认 512**：现有帧尺寸（用仓库 `agent_protocol.build_frame` 复算；不是 E18 测量）：

| 现有 v2 帧 | v2 payload | COBS 帧（含尾 `0x00`） | 512 能否放入 link payload |
| --- | --- | --- | --- |
| `LOG_SET`，36 条规则/片 | 476 B | 484 B（最坏 ≤485 B） | 能 |
| `LOG_SET`，35 条规则/片 | 463 B | 471 B（最坏 ≤472 B） | 能 |
| `IMAGE_CHUNK`（非末块 452B 像素） | 480 B | 489 B（最坏；`486 + ceil(486/254) + 1 = 489`） | 能（但 UART 本轮仍不使用，见下） |
| `LOG_EVENT`（最大 `LOG_BODY=192`） | 211 B | 219 B | 能 |
| `GROUP_SET`（32 槽） | 168 B | 176 B | 能 |

注意：

- 此前“非图像都 ≤219B”的口径不完整：`LOG_EVENT` 最大 219B，但 `LOG_SET` 36 条/片可达 484/485B；512 下两者均能装入。
- **能装入 ≠ 支持/宣称**：UART 本轮明确 `AGENT_ENABLE_IMAGE=0`，`uart_transport_caps()` 中 `image` 恒 `False`，显式 `opt_in=("image",)` 抛 `ValueError`；不从“512 ≥ 489”推导出图像可用。图像仍只在 USB CDC 路径，本原型不碰 USB 路径。
- 本原型未改 `protocol/agent-v2.txt`：该文件仍写“UART requires separately verified integrity support before use”。本原型只是主机侧预备；真正生产化还需要 MCU 侧实现、协商/能力门控、端到端测试与 E18 验收。
- 链路帧头/CRC/SLIP 是新增的 UART 传输封装；USB CDC 现有 COBS 无 CRC 帧不变。

---

## 4. 主机侧 API（`smartcar_debug.uart_transport`）

### 4.1 帧层公共符号

| 符号 | 说明 |
| --- | --- |
| `UartFrame(sequence, payload=b"", frame_type=0)` | 冻结 dataclass；校验 `0..0xFFFF`/u8，payload 接受 bytes-like 并转为 `bytes` |
| `crc16_ccitt_false(data)` | CRC-16/CCITT-FALSE，返回 int |
| `slip_encode(raw)` | SLIP 转义 + 追加单个 `END` |
| `build_raw_frame(frame, *, max_payload=512)` | 生成 header+payload+CRC（未转义 raw） |
| `parse_raw_frame(raw, *, max_payload=512)` | 严格解析单帧；失败抛 `UartFrameError`（`.reason`）或 `UartFrameTooLarge` |
| `UartFrameEncoder(*, max_payload=512)` | `.encode(frame)` → wire 字节；`.encode_raw(frame)` → raw；`.max_payload` |
| `UartFrameDecoder(*, max_payload=512)` | `.feed(data) -> list[UartFrame]`；`.reset()`；`.snapshot()`；线程安全（独立锁） |
| `SequenceCounter(start=0, *, maximum=0xFFFF)` | `.next()`、`.peek()`；线程安全 u16 回绕计数器 |
| `max_raw_frame_size(max_payload)` / `max_encoded_frame_size(max_payload)` | 对应上限（默认 522 / 1045） |

`UartFrameError.reason` 取值：`bad_crc`、`bad_length`、`bad_header`、`too_large`。`UartFrameTooLarge` 的 reason 为 `too_large`。`UartFrameDecoder.feed` 对坏帧**不抛异常**，只计数并丢弃。

### 4.2 `UartTransport` 构造

```python
UartTransport(
    port: str,
    baud: int = 115200,
    *,
    serial_factory=None,
    serial_instance=None,
    max_payload: int = 512,
    rx_queue_size: int = 256,
    tx_queue_size: int = 8,
    poll_timeout: float = 0.05,
    write_timeout: float = 0.2,
    send_timeout: float = 1.0,
    initial_sequence: int = 0,
)
```

| 参数 | 默认 | 说明 |
| --- | --- | --- |
| `port` | 必填 | 非空字符串；原样传给后端/状态，不硬编码 `COM*`/RT1064 端口 |
| `baud` | `115200` | 任意正整数；不硬编码档位/白名单；默认语义为 8N1（由后端/线路配置保证，原型不强制） |
| `serial_factory` | `None` | 每次 `open()` 调用 `factory(port=..., baudrate=..., timeout=..., write_timeout=...)`；默认懒加载 `serial.Serial` |
| `serial_instance` | `None` | 直接注入 pyserial-like 对象；与 `serial_factory` 二选一。关闭后再次 `open()` 时若 `is_open is False` 会调用其 `open()`（若存在） |
| `max_payload` | `512` | 链路 payload 上限；`state()["max_payload"]` 暴露；编码/解码/传输共用 |
| `rx_queue_size` | `256` | 解码后 RX 帧队列容量；满时丢最旧帧并计 `rx_dropped` |
| `tx_queue_size` | `8` | TX 准入容量：同时处于“已在写 + 等待前一个写者”的写者数上限；超出者在 `send_timeout` 内等待，超时抛 `UartSendTimeout` 并计 `backpressure_timeouts` |
| `poll_timeout` | `0.05` | 传给后端的读超时（pyserial `timeout`）；影响读线程退出/响应延迟 |
| `write_timeout` | `0.2` | 传给后端的单次写超时；工厂默认实际传 `min(write_timeout, send_timeout)` |
| `send_timeout` | `1.0` | `write(..., timeout=None)` 的默认总预算：等待槽位 + 等待前一个写者 + 后端传输 |
| `initial_sequence` | `0` | 自动链路序号起点（0..0xFFFF） |

非法参数（空端口、baud≤0、队列/超时非正、`max_payload` 越界、`nan`/`inf`、同时给 factory/instance 等）在构造时抛 `ValueError`/`TypeError`。

### 4.3 方法语义

#### `open() -> UartTransport`

- 幂等：已经打开时直接返回 `self`，不重启读线程、不增加 `open_count`。
- 通过工厂/注入对象取得后端；不调用 `wake_cdc_port`，不写 `dtr`/`rts`，不调用 `reset_input_buffer`。
- 重置解码器解析状态并清空 RX 队列（上一次会话残留帧被丢弃，不计数为 `rx_dropped`）；累计计数器保留；`last_error` 清空；启动 daemon 读线程。
- 打开失败：清理后抛 `UartOpenError`（`__cause__` 为原始异常），`open_errors += 1`，`last_error` 记录原因，状态保持关闭。工厂返回 `None` 同样视为失败。

#### `close() -> None`

- 幂等、可重复调用；未打开时仅置关闭标志，不增加 `close_count`。
- 置关闭标志 → 唤醒等待中的写者/读者 → 关闭后端 → 等待读线程退出（最多 `_READER_JOIN_TIMEOUT=1.0s`；超时不阻塞返回）。
- 正在阻塞的 `read()` 被唤醒：队列中**已解码**的帧仍可继续 `read()` 取出；取空后再 `read()` 抛 `UartClosedError`。
- 正在进行的 `write()` 被后端关闭打断后抛 `UartClosedError`（不计 `write_errors`）；等待 TX 槽位的写者被唤醒后同样抛 `UartClosedError`。
- 下一次 `open()` 会清空旧 RX 队列并重置解码器；累计计数继续保留。
- 后端 `close()` 抛异常时继续清理并计 `close_errors`，不向外抛。

#### `write(payload, *, frame_type=0, sequence=None, timeout=None) -> UartFrame`

- 仅接受 bytes-like；`payload` 超 `max_payload` 抛 `UartFrameTooLarge`（不等待、不发字节）。
- **发送完成定义**：所有 SLIP 编码后的 wire 字节已被后端 `write()` 接受（支持 partial write 循环累计），返回已发送的 `UartFrame`（含自动分配的链路序号）。**这不是对端 ACK**；业务 ACK/超时/重传由上层 v2 负责。
- 超时预算 `timeout`（默认 `send_timeout`）覆盖：等待 TX 准入槽位、等待前一个写者、字节传输。等待槽位/前一个写者超时 → `UartSendTimeout(sent=0,total=0)` 且 `backpressure_timeouts += 1`；传输阶段超时 → `UartSendTimeout(sent,total)`（已接受的 wire 字节数/总字节数），`send_timeouts += 1`。
- 后端写抛 `TimeoutError`/pyserial `SerialTimeoutException` 时，若总预算未耗尽会重试（已写偏移不回退，不重复字节）；预算耗尽才抛超时。后端非超时异常 → `UartWriteError` 且 `write_errors += 1`（关闭中则映射为 `UartClosedError`）。
- 后端的单次 `write()` 调用可能阻塞到其自身 `write_timeout`：默认工厂传入 `min(write_timeout, send_timeout)`，所以默认参数下不会明显超出 `send_timeout`；若显式传比后端 `write_timeout` 更短的 per-call `timeout`，最坏可能多等至多一个后端 `write_timeout`。注入的 `serial_instance` 需自行设置合适的 `write_timeout`。
- 并发写由 TX 锁串行化；自动序号在独占权内分配，因此 wire 顺序与序号分配顺序一致。显式 `sequence` 不推进自动计数。
- 编码/字段非法（如 `frame_type` 越界、显式 `sequence` 越界、timeout≤0）在等待前抛 `ValueError`/`TypeError`，无副作用。

#### `read(timeout=None) -> UartFrame | None`

- 返回下一个已解码帧；`timeout=None` 无限等待；`timeout=0` 非阻塞轮询；超时返回 `None`。
- 队列有帧时优先返回（即使已 `close()`）；队列空且未打开/已关闭 → `UartClosedError`；读线程异常停止且未关闭 → `UartReadError`（`__cause__` 为原始异常）。
- 单次只返回一帧；需要批量时循环调用。
- 非法 timeout（负数、`nan`、`inf`、bool、字符串）抛 `ValueError`/`TypeError`。

#### `state() -> dict`

返回可 JSON 序列化的**新快照**（每个 dict 都是副本，调用方可修改而不影响内部）。完整键：

```json
{
  "transport": "uart",
  "port": "uart-device-0",
  "baud": 115200,
  "open": true,
  "online": true,
  "reader_alive": true,
  "backend": "pyserial",
  "max_payload": 512,
  "frames_rx": 0,
  "frames_tx": 0,
  "bytes_rx": 0,
  "bytes_tx": 0,
  "rx_queue_depth": 0,
  "rx_queue_capacity": 256,
  "tx_inflight": 0,
  "tx_capacity": 8,
  "tx_busy": false,
  "next_sequence": 0,
  "open_count": 1,
  "close_count": 0,
  "errors": {
    "bad_crc": 0,
    "bad_length": 0,
    "bad_header": 0,
    "bad_escape": 0,
    "too_large": 0,
    "rx_dropped": 0,
    "send_timeouts": 0,
    "backpressure_timeouts": 0,
    "write_errors": 0,
    "read_errors": 0,
    "open_errors": 0,
    "close_errors": 0,
    "last_error": null
  }
}
```

（上例为默认 pyserial 后端打开后、尚未收发时的字段形状示例，不是某次真机快照。）

| 顶层字段 | 含义 |
| --- | --- |
| `transport` | 恒为 `"uart"`（`UartTransport.transport`） |
| `port` / `baud` / `max_payload` | 构造配置 |
| `open` | 传输会话当前打开（`open()` 成功后、`close()` 前为 true） |
| `online` | `open && reader_alive && reader_error is None`；读线程失败时为 false |
| `reader_alive` | 读线程是否存活（读线程 finally 置 false） |
| `backend` | 当前/最近一次打开的后端标签：`"pyserial"` 或 `"injected"`；首次打开前为 `null` |
| `frames_rx` / `bytes_rx` | 解码器累计成功帧数 / 送入解码器的原始字节数（含噪声、END、坏帧） |
| `frames_tx` / `bytes_tx` | 成功写完成累计帧数 / 接受的 wire 字节数（超时/失败的部分字节不计入） |
| `rx_queue_depth` / `rx_queue_capacity` | 已解码待读帧数 / 队列容量 |
| `tx_inflight` / `tx_capacity` / `tx_busy` | 已准入的写者数（含正在写和等前一个写者）/ TX 容量 / 是否正有写者独占后端 |
| `next_sequence` | 下一次自动写将使用的链路序号 |
| `open_count` / `close_count` | 成功打开次数 / 实际关闭次数 |
| `errors` | 见 §2.5 与 `UART_ERROR_KEYS`；键始终齐全 |

### 4.4 后端注入与约束

- `serial_factory(**kwargs)` 收到 `port`、`baudrate`、`timeout`、`write_timeout` 四个关键字参数；默认工厂为懒加载 `import serial; serial.Serial(**kwargs)`。模块导入本身不依赖 pyserial（本次测试运行时没有 pyserial，仍全部通过）。
- `serial_instance` 直接使用已有对象；若 `is_open is False` 且提供 `open()` 会先调用。
- 后端所需最小面：`read(size)->bytes`（遵守创建时 timeout）、`write(bytes-like)->int|None`（可部分写；`None` 视为全写）、`close()`；可选 `in_waiting`、`is_open`、`open()`、`timeout`、`write_timeout`。
- **不调用**：`wake_cdc_port`、DTR/RTS、`reset_input_buffer`；测试 fake 记录 `dtr_writes/rts_writes/reset_input_buffer_calls` 均为 0，且模块不导出/不引用 `wake_cdc_port`。
- 不传 `exclusive`、流控、字节格式等额外打开参数；8N1/无流控是默认假设，生产接入时应由端口配置显式保证。

### 4.5 线程模型与背压

- **RX**：一个 daemon 读线程循环 `in_waiting`/`read(n)` → `UartFrameDecoder.feed` → 入 bounded deque。队列满时丢最旧帧，计 `rx_dropped`；`read()` 在条件变量上等待。读线程异常（后端读抛异常）记录 `read_errors`/`last_error`、`online=false`、唤醒读者；`read()` 抛 `UartReadError`。此时后端对象仍被视为打开（`open=true`）；因 `open()` 在已打开时是幂等的，调用方需**先 `close()` 再 `open()`** 才能重建读线程；原型不自动重连。
- **TX**：`_lock`/`_tx_cond` 管理准入（最多 `tx_queue_size` 个写者）与独占（同一时间仅一个写者调用后端）。等待/重试期间不持有锁调用阻塞后端。`write()` 同步阻塞直到完成/超时/关闭。
- 锁顺序：`_lock` 与 `_rx_cond` 不嵌套持有（除条件 notify 的短暂临界区），避免读线程/状态读取/关闭互锁；`state()` 可在任意时刻调用，不阻塞在串口 I/O 上。
- **关闭**：`close()` 置 `_opened=false`、`_closing` 事件、唤醒所有条件变量、调用后端 `close()` 并 join 读线程最多 1s。写者可能在后端 `write()` 返回/抛错后才发现关闭，随后统一抛 `UartClosedError`。
- 若后端不遵守 `close()` 解除阻塞的约定，读线程可能存活到 `poll_timeout` 或更久；由于是 daemon，不会阻止进程退出，但 `reader_alive` 可能短暂为 true（`open=false`）。这是原型边界，见 §7。
- 背压策略：RX 有界丢最旧；TX 有界准入 + 超时拒绝。**不**做无界内存增长；不暂停串口读取来反压远端（那只会让驱动缓冲溢出），而是显式丢帧并计数。

### 4.6 异常类型

| 异常 | 父类 | 场景 |
| --- | --- | --- |
| `UartTransportError` | `RuntimeError` | 基类 |
| `UartClosedError` | `UartTransportError` | 未 open/已 close；读/写时关闭；close 打断写 |
| `UartOpenError` | `UartTransportError` | 后端创建/打开失败（含默认工厂无 pyserial） |
| `UartReadError` | `UartTransportError` | 读线程失败或意外停止 |
| `UartWriteError` | `UartTransportError` | 后端写非超时异常 |
| `UartSendTimeout` | `UartTransportError` | 写超时；属性 `sent`/`total`（背压等待超时为 0/0） |
| `UartFrameError` | `ValueError` | 帧编码/解析错误；`reason` |
| `UartFrameTooLarge` | `UartFrameError` | payload/raw 超限；`reason="too_large"` |

---

## 5. 能力降级建议（给后续 `transport_caps`；未接入）

> **状态：仅建议常量/函数，未接 Workbench、未写入任何 API、未参与门控、未与固件协商。**
> 下文阈值/默认值是未来 `transport_caps` 的草案输入，**不是** E18 实测结论，也不能当作“UART 已支持”的宣称。实际启用必须结合 MCU 固件配置、`AGENT_ENABLE_IMAGE`、带宽/延迟实测与显式协商。

### 5.1 常量与建议默认值

| 常量 | 值 | 含义 |
| --- | --- | --- |
| `CAP_WATCH` | `"watch"` | 基础 Watch；恒建议开启 |
| `CAP_READ_VALUE` | `"read_value"` | 基础读值；恒建议开启 |
| `CAP_SHORT_RECORD` | `"short_record"` | 短录；恒建议开启 |
| `CAP_WRITE_ACK` | `"write_ack"` | 带 ACK 的写（业务层 v2 ACK）；恒建议开启 |
| `CAP_IMAGE` | `"image"` | 图像；**本轮恒 `false`**，`opt_in` 含它直接 `ValueError` |
| `CAP_VOFA_HIGH_RATE` | `"vofa_high_rate"` | 高率 VOFA；低速默认关，`baud ≥ 921600` 才默认开 |
| `CAP_LONG_RECORD` | `"long_record"` | 长录；默认关，仅显式 `opt_in` 开 |
| `CAP_LOG_FLOOD` | `"log_flood"` | LOG 洪泛；默认关，仅显式 `opt_in` 开 |

- `UART_BASELINE_CAPABILITIES = {watch, read_value, short_record, write_ack}`
- `UART_OPT_IN_CAPABILITIES = {long_record, log_flood}`
- `UART_LOW_SPEED_DISABLED_CAPABILITIES = {image, vofa_high_rate, long_record, log_flood}`
- `UART_ALL_CAPABILITIES` 为包含以上 8 项的固定顺序元组
- `VOFA_HIGH_RATE_MIN_BAUD = 921600`：**建议值、未在 E18 实测**；不代表 921600 一定达标，也不代表低于它绝不能跑低速 VOFA
- `uart_theoretical_bytes_per_second(baud) = baud // 10`：8N1 理论字节上限（不含 SLIP 膨胀、协议头、驱动/调度开销），仅预算上限；例如 115200→11520B/s、921600→92160B/s

### 5.2 `uart_transport_caps(baud, *, opt_in=()) -> dict[str, bool]`

策略：

1. 基础 4 项恒 `true`。
2. `vofa_high_rate`：`baud >= VOFA_HIGH_RATE_MIN_BAUD` 时默认 `true`，否则 `false`（低速即使 `opt_in=("vofa_high_rate",)` 也不开，避免把低速率标成高率 VOFA）。
3. `image`：恒 `false`；`opt_in` 里出现 `image` → `ValueError`（装得下也不宣称，本轮 UART image 关闭）。
4. `long_record`、`log_flood`：默认 `false`；仅当在 `opt_in` 中显式列出时 `true`。在低速显式 opt-in 是调用方自担风险，函数不保证带宽足够。
5. 未知能力名 → `ValueError`；`opt_in` 传单个字符串 → `TypeError`；非法 baud → `ValueError`。

示例：

```python
uart_transport_caps(115200)
# {'watch': True, 'read_value': True, 'short_record': True, 'write_ack': True,
#  'vofa_high_rate': False, 'image': False, 'long_record': False, 'log_flood': False}

uart_transport_caps(921600)
# 仅 vofa_high_rate 变 True；image/long_record/log_flood 仍 False

uart_transport_caps(921600, opt_in=("long_record", "log_flood"))
# long_record/log_flood 为 True；image 仍 False
```

### 5.3 给后续 `transport_caps` 的映射建议（未实现）

- 未来可在设备/传输快照里为 UART 增加类似：
  ```json
  {
    "transport": "uart",
    "baud": 115200,
    "max_payload": 512,
    "features": { "watch": true, "read_value": true, "short_record": true,
                  "write_ack": true, "vofa_high_rate": false, "image": false,
                  "long_record": false, "log_flood": false },
    "source": "host_policy_unverified"
  }
  ```
  但必须标明 `source`（建议/未验证 vs 固件协商/实测），不要把主机建议伪装成固件声明或实测能力。
- 低速默认关 image/高率 VOFA/长录/LOG 洪泛；基础 Watch/读值/短录/带 ACK 写保留。
- LOG 在 UART 上应额外按 baud/能力门控；如需 `LOG_SET` 36 条/片，双方 `max_payload` 至少 485（本轮 512），且无带内协商时要靠配置一致；若配置成更小，需降分片或拒绝 LOG，不能静默截断。
- 图像即使能装进 link payload，本轮 UART 仍关闭（`AGENT_ENABLE_IMAGE=0`）；要启用需另行评审、开启图像能力协商、提高 payload 余量并做 E18 带宽/丢帧/延迟实测。
- 该策略函数**未被** `app.py`、`workbench.py`、`serial_device.py`、前端或 VS Code 引用；本轮不做运行时自适应降级（如按丢帧/超时自动关能力）。

### 5.4 与并行 `transport_caps.py` 的名称对照（建议、待合并，不是代码依赖）

并行子 Agent 已交付 [`gateway/smartcar_debug/transport_caps.py`](../gateway/smartcar_debug/transport_caps.py) 及其测试（本轮复跑 `tests.test_transport_caps`：38 tests OK，0.089s）；它是独立的 `advisory=True` 预算/降级纯模型，**未接 Workbench**，当前也**未 import 本模块**，两边均不是实测结论。`transport_caps.PRESETS` 的 UART 预设为 `uart_low`（1600 samples/s、32ch、50Hz）与 `uart_mid`（6400、32、200Hz），均带 `degraded_reasons`（image/continuous_recording/vofa_high_rate/log_flood 限制），`max_vofa_rate_hz=50`、`max_log_rate_hz=20`。与本模块建议常量的概念对照：

| 本原型 `CAP_*`（`uart_transport_caps`） | `transport_caps.py` 对应 | 合并时需注意的口径差异 |
| --- | --- | --- |
| `CAP_WRITE_ACK`（恒 True） | `business_commands`（`mcp_write`、`param_flash` 依赖它） | 本原型只表达“带 ACK 写”基础能力；MCP 写/Flash 另有授权与实现门控，不能由它直接推导 |
| `CAP_WATCH`、`CAP_READ_VALUE`、`CAP_SHORT_RECORD`（恒 True） | 基线，不单列 feature（短录以内为基线，长录才是 `continuous_recording`） | 本原型 `short_record` 为策略名；实际“短录”阈值见 transport-caps 的 `SHORT_RECORDING_SECONDS` |
| `CAP_IMAGE`（恒 False，`opt_in` 抛错） | `image`（UART 两个预设均无此 feature，`image_disabled`） | 一致：UART 本轮不提供 image |
| `CAP_VOFA_HIGH_RATE`（低速 False；`baud≥921600` 才默认 True） | `vofa_wave` + `max_vofa_rate_hz=50`（低/中档仍允许限速波形） | 口径不同：本原型关的是“高率”档，transport-caps 是“允许波形但限速”；合并时需明确 `vofa_high_rate=true` 对应放宽 `max_vofa_rate_hz`，而非 `vofa_wave` 本身 |
| `CAP_LONG_RECORD`（默认 False，仅 opt-in） | `continuous_recording`（UART 两预设均无，`continuous_recording_disabled`） | 一致：长录默认关；短录基线仍可用 |
| `CAP_LOG_FLOOD`（默认 False，仅 opt-in） | `log` + `max_log_rate_hz=20`（UART 预设允许限速 LOG，`log_flood_limited`） | 口径不同：本原型关的是“洪泛/无限速”，transport-caps 是“允许 LOG 但限速 20Hz”；合并时需把 `log_flood` 映射到解除/放宽限速，且 512 已容纳 36 条/片 `LOG_SET` 不改变“本轮 LOG 默认关闭”的产品口径 |

说明：本原型的 `uart_transport_caps()` 是简单的 baud 策略助手；`transport_caps.py` 是资源预算/降级模型。二者合并前，**不能把任一方的 `True`/预设值当成固件协商或 E18 实测能力**；`VOFA_HIGH_RATE_MIN_BAUD=921600` 仅是前者的建议阈值，`uart_low`/`uart_mid` 的带宽数字同样为建议预算。

---

## 6. 测试与证据

### 6.1 运行方式与结果

从仓库根目录（使用带 `unittest` 的 Python 3.11+；本机使用 bundled Python 3.12.14，**无 pytest、无 pyserial**）：

```powershell
python -m unittest tests.test_uart_transport -v
```

本轮结果（退出码 0）：

```text
Ran 43 tests in 0.872s
OK
```

- 套件共 **43** 个测试方法（`Select-String '^    def test_'` = 43），全部通过。
- 测试**不**导入/打开真实 pyserial：模块懒导入 pyserial，测试只注入内存 fake；默认 pyserial 后端路径本身未在真机/真实依赖下执行，见 §7。
- 测试不启动 Workbench/HTTP、不读写 E18、不连真车。

### 6.2 内存 fake 串口

`tests/test_uart_transport.py` 内实现 `MemorySerial`/`MemoryPipe`（仅测试使用，不属于交付 API）：

- 两个端点组成全双工内存管道：`transport_side` 注入 `UartTransport`，`device_side` 提供 `inject()/received()` 供测试扮演对端。
- `read(size)` 在条件变量上阻塞到 timeout/数据/关闭；`write(data)` 可配 `max_write_chunk`（部分写）、`write_gate`（阻塞写）、`stall_after_bytes`（写若干字节后永久停顿）、`write_failure`（非超时错误）；可配 `read_failure`。
- 记录 DTR/RTS 写次数、`reset_input_buffer` 调用次数，用来断言 UART 未触发 CDC 唤醒；`open()/close()` 计数用于重开/关闭断言。

### 6.3 覆盖清单（按测试类）

| 测试类（数量） | 覆盖 |
| --- | --- |
| `FramingTests`（8） | CRC-16/CCITT-FALSE 检查值 `0x29B1`、空串初值；raw 字段/LE/CRC 位置与往返；SLIP 转义/尾 END/最坏长度界、默认 512/522/1045；帧字段校验与 bytes-like 归一；可配 `max_payload` 的编码限制；`parse_raw_frame` 的 `bad_header/bad_length/bad_crc/too_large` 原因；`SequenceCounter` 回绕、边界校验、多线程唯一性 |
| `DecoderTests`（7） | 1/2/3/5/7/16/整包分片与任意随机分片；粘包 + 前导/中间/尾部空 END；坏 CRC 丢弃计数并恢复；短帧/声明长度不符/多余字节计 `bad_length`；坏 magic、非法转义、悬空 ESC 计 `bad_header`/`bad_escape` 并恢复；`max_payload` 与 raw 上限（声明超限、缓冲超限）计 `too_large` 且不撑大缓冲；`reset()` 丢弃半帧但保留累计计数、`snapshot()` 独立副本 |
| `CapabilityTests`（4） | 115200 低速默认：基础 4 项 True、image/高率 VOFA/长录/LOG 洪泛 False；阈值边界；921600 高率默认 vofa True 其余 False；`opt_in` 只开长录/LOG 洪泛；`image` 任意 baud 都拒绝（ValueError）；未知能力/非法 baud/字符串 opt_in；8N1 理论上限 |
| `TransportBasicsTests`（8） | open 前/后/关闭/重开完整 `state` 形状与计数；重复 open 幂等、关闭幂等；残留 RX 队列在重开时清除、序号跨会话保留；`serial_factory` 参数（任意 port/baud、timeout/write_timeout/`min`）；`serial_instance` 注入、关闭、重开调用其 `open()`；无 DTR/RTS/reset_input_buffer、无 wake_cdc_port 符号；构造参数校验；打开失败/工厂返回 None 的 `UartOpenError` 与 `open_errors`；写-读往返与空闲/零超时；`state()` 深拷贝；写/读参数非法无副作用、超限 `UartFrameTooLarge` 为 `ValueError` 子类 |
| `TransportTrafficTests`（11） | 读线程下的逐字节分片 + 粘包 + 空 END；坏 CRC 与 600B 超限帧计数并继续读；RX 队列容量 2 时 5 帧丢最旧 3 帧、保留 seq 3/4；链路序列 `FFFE→FFFF→0→显式 1234→1` 回绕且显式不推进；`max_payload=8` 在写/读两侧生效；后端每次只写 3B 的部分写完整往返；4 线程×10 帧并发写全部序列化、40 帧无交错、序号 0..39 与 wire 顺序一致、集合无丢；TX 容量 1 时第二个写者 80ms 背压超时、`backpressure_timeouts=1`、第一个写者释放后完成且第二个未落线、随后写成功；后端永久阻塞时 80ms `send_timeout` 报 `UartSendTimeout(sent=0,total=wire)`、无 `bytes_tx`；写 3B 后停顿报 `sent=3`、`total=wire`、无 `frames_tx`；后端非超时错误 → `UartWriteError`、`write_errors=1`、序号已消耗且恢复后可写 |
| `TransportLifecycleTests`（5） | `read(timeout=None)` 阻塞被 `close()` 唤醒并抛 `UartClosedError`；关闭后仍可取完已解码队列帧、取空后读/写抛 `UartClosedError`；`close()` 打断阻塞写（`UartClosedError`、不计 `write_errors/send_timeouts`、`tx_busy/tx_inflight` 清零）；读线程失败（`read_failure`）→ `online=false`、`read_errors=1`、`read()` 抛 `UartReadError`、`close()` 可清理；关闭再 `open()` 重置半帧解析状态、残留后缀不拼成旧帧 |

覆盖了任务要求的：任意字节流分片、粘包、坏 CRC 丢弃计数、最大帧长、序号回绕、背压（RX 有界丢最旧 + TX 有界准入/超时）、关闭（阻塞读唤醒、队列排空、阻塞写打断、读线程失败）、线程安全（并发写、序号、状态快照、关闭唤醒）、发送完成/超时（部分写、背压等待超时、后端停顿超时、部分进度超时）、`state` 的 transport/baud/errors、可注入串口对象、无 CDC 唤醒/无 RT1064 硬编码。

### 6.4 关键边界断言（便于审阅）

- 坏 CRC 帧**不**产生任何 `UartFrame`；计数递增后下一个合法帧可读。
- 超限帧不会无限缓冲：声明超限在 8B 头处即丢弃；缓冲超过 raw 上限在下一字节即丢弃。
- RX 队列满时丢弃最旧帧（测试读出的 seq 为 3/4，而非 0/1），`rx_dropped=3`。
- TX 容量 1 时，背压超时的第二个写者未调用后端；`backpressure_timeouts` 是 `send_timeouts` 的子集。
- 后端永久阻塞：`UartSendTimeout.sent=0` 且 `total=len(wire)`；写 3B 后停顿：`sent=3`、`frames_tx=0`、`bytes_tx=0`。
- `close()` 后：阻塞读者得到 `UartClosedError`、已入队帧仍可读完、阻塞写者得到 `UartClosedError`；`tx_busy=false`、`tx_inflight=0`。
- 超时/并发用例不依赖过紧时序：超时用例断言区间较宽（≥0.05s、<1s），并发用例用 `Barrier`/Event/轮询条件；完整套件约 0.8–0.9s。

---

## 7. 未覆盖 / 未验证 / 已知原型边界

### 7.1 明确未验证

- **未在 E18、真实 UART、USB-TTL 转接器或香橙派板载 UART 上运行**；没有真实波特率误差、时钟漂移、线路噪声、EMI、地弹、RS485 方向控制、硬件流控、DMA/中断丢字节的测试。
- **未接 Workbench**：没有把它接到 `SerialTransport`/设备服务/`workbench.py`/HTTP/前端/VS Code；没有“USB 不可用自动切 UART”的运行时逻辑；没有新增真实 API 字段。`transport_caps` 仅为本文件里的建议函数/常量。
- **未实现/未验证 MCU 侧**：没有在 E18 固件添加 SLIP/CRC16 编解码、UART 端口、`Agent_PortSubmit` 适配；没有 C 与 Python 的双向向量互验（参考向量见 §2.2 可作起点）。
- **未验证真实 v2/COBS 端到端**：本原型不解析 v2/COBS；payload 原样承载 COBS v2 帧（含尾 `0x00`）是约定/上层集成方式，未在真实 `CobsDecoder` + Workbench 会话上跑通 HELLO/CAPS/订阅/读值/LOG/PERSIST。
- **未测带宽/延迟/CPU**：Python 逐字节 SLIP 与逐位 CRC 仅作参考实现，未做吞吐/延迟基准；不能据此声称 115200/921600/更高 baud 下可承载 32 路 1 kHz、1 kHz 控制、低延迟写、图像或高率 VOFA。`VOFA_HIGH_RATE_MIN_BAUD=921600`、8N1 `baud//10` 仅为预算建议/理论上限。
- **未验证** `max_payload=512` 下 MCU 接收缓冲、日志 36 条/片、`LOG_SET` 484/485B 与 IMAGE 489B 的真实吞吐/抖动；`AGENT_ENABLE_IMAGE=0` 仅作为本轮口径，未在固件侧验证开关组合。
- **未验证**长录、LOG 洪泛、图像在 UART 下的任何实际行为；能力建议未接入任何运行时门控。
- **未验证** pyserial 默认后端路径：测试环境无 pyserial，43 项全走 fake；默认工厂仅 5 行懒加载逻辑，未在真实 `serial.Serial` 上执行（`exclusive`、`write_timeout` 行为、驱动 close 解锁读线程等需真机/装 pyserial 后验证）。
- **未实现**：链路协商/版本协商（`LINK_CAPS`/`LINK_SET`）、链路 ACK/重传/去重、分片重组、心跳/断线重连、运行时自适应能力降级、拥塞控制、优先级队列/多路复用、`frame_type` 业务语义、计数器重置 API、`transport_caps` 与 API/数据库集成。

### 7.2 原型边界/已知限制

1. **发送完成 ≠ 对端收到/ACK**：`write()` 在后端接受全部字节后返回；丢包、对端未处理、链路中断都可能发生。业务可靠性由上层 v2 ACK/超时负责。
2. **超时语义的边界**：`send_timeout` 在两次后端写调用之间检查，单次阻塞的后端 `write()` 可能超出剩余预算至多一个后端 `write_timeout`；默认工厂把 `write_timeout` 限制为 `min(write_timeout, send_timeout)`，注入实例需自配。超时后已写入的前缀字节可能已到线上，接收端会因缺少 `END`/坏 CRC 丢弃，下一次 `END` 后恢复；不自动重传。
3. **失败写的序号消耗**：编码后、后端写失败/超时时自动序号已消耗，不重用；调用方可自行记录/显式指定序号。
4. **读线程失败不自动关闭**：`online=false`、`open=true`；调用方需 `close()`/重开；失败期间 `write()` 仍可能尝试后端（除非关闭）。原型不自动重连。
5. **`close()` join 只有 1s**：后端 `close()` 不解除阻塞读的不规范实现可能让读线程在 `poll_timeout` 或更久后才退出（daemon）；`state()` 可能短暂显示 `open=false` 而 `reader_alive=true`。
6. **`last_error` 不清空**：仅成功 `open()` 清空；成功写后仍保留上次错误文本；以累计计数为准。`close_errors` 仅记录不抛。
7. **RX 队列 drop-oldest / TX 有界拒绝**：消费慢或 `send_timeout` 过短会丢帧/超时，不重试；生产使用需按实际采样/记录速率调 `rx_queue_size`、`tx_queue_size`、`poll_timeout`、`send_timeout`。
8. **`max_payload` 无带内协商**：主机与 MCU 必须一致（本轮 512）；未来若各端配置不同，主机超限 `UartFrameTooLarge`、MCU 侧拒收/计 `too_large`，不会静默截断。LOG 分片若将来调小 `max_payload` 需同步降分片（35 条/片 → 471B）或关闭 LOG。
9. **`frame_type` 未定义业务值**：通用链路层只是透传 u8 标签（0..255，默认 0；测试/参考向量可用非 0 验证转义）；本轮 UART v2 集成 profile 约定只用 `0`，MCU 侧对非 0 可丢弃并计 `bad_type`，主机接入层必须使用默认 `frame_type=0`。原型本身没有类型路由、分片/重组或 ACK 生成，也没有实现 v2 profile 过滤；v2 业务全部在 payload 内。
10. **无硬件流控/RS485/线路配置**：不设置 DTR/RTS/流控/字节格式；8N1 无流控是假设；某些 USB-TTL 适配器的复位/控制线行为需实物确认。
11. **未做线程压力/内存/长稳**：并发测试为 4 写者×10 帧的最小并发覆盖；未做长时间运行、队列抖动、断线重连、随机字节 fuzz 的大规模测试。
12. **无 `transport_caps` 实际接入**：能力常量/函数只是建议，不代表固件能力；任何对外发布前需与固件/实测/产品口径核对。

### 7.3 建议的后续工作（另立任务，不在本轮）

1. MCU 侧按 §2 实现 SLIP + 8B 头 + CRC16/CCITT-FALSE，使用 §2.2 参考向量与主机互通；开启 `AGENT_ENABLE_IMAGE=0`，先 115200 8N1 单变量读回。
2. 在真实转接器/板载 UART 上验证：噪声/分片/粘包/坏 CRC/溢出/重同步、真实波特率误差、收发缓冲与 CPU 占用、低延迟写、掉线重连。
3. 设计并实现带内能力/CRC/`max_payload` 协商与门控（是否采用 `LINK_CAPS`/`LINK_SET` 另行评审）；更新 `protocol/agent-v2.txt` 前需硬件与协议评审。
4. 将 UART 端口接入设备服务/Workbench 的传输选择与 `transport_caps` 统一能力发布；接入前先补主机↔Edge/真实 v2 的端到端测试。
5. 用实测数据（吞吐、P95 延迟、丢帧、队列峰值）校准 `VOFA_HIGH_RATE_MIN_BAUD` 与 LOG/长录/图像门控，不以本文建议值直接上线。

---

## 8. 参考

- 本原型实现：[`gateway/smartcar_debug/uart_transport.py`](../gateway/smartcar_debug/uart_transport.py)
- 本原型测试：[`tests/test_uart_transport.py`](../tests/test_uart_transport.py)
- 现有 v2 协议（未改）：[`protocol/agent-v2.txt`](../protocol/agent-v2.txt)
- 现有 USB CDC/串口与移植限制：[`gateway/smartcar_debug/serial_device.py`](../gateway/smartcar_debug/serial_device.py)、[`docs/porting/README.md`](porting/README.md)（尤其“消息接入通道”与“UART 正式生产使用前还需要双方协商的 CRC16/发送完成语义”）
- 现有协议助手（用于尺寸复算，未改）：[`gateway/smartcar_debug/agent_protocol.py`](../gateway/smartcar_debug/agent_protocol.py)
- 并行配套（由其他子 Agent 维护，以最终仓库为准）：[`docs/porting/uart-mcu-port.md`](porting/uart-mcu-port.md)（MCU 侧端口规格/对照；已落盘，与本文 512/522/1045 口径一致，约定 v2 profile `frame_type=0`）、[`docs/传输回退与能力降级设计.md`](传输回退与能力降级设计.md)（回退与能力降级设计；已落盘）。任何分叉以 lead 仲裁为准。
