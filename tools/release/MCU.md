# MCU 接入

把 `smartcar_port.c` 加入应用的 C99 源文件，把本目录加入头文件路径。应用只需包含 `smartcar_port.h`。两个文件已含 Agent v2 协议、内存访问检查和轮询端口。不要同时编译原始 Agent 核心或其他端口。

## 接入 UART 或 USB CDC

先用一个 32 位对齐、独立且只读的测试变量验证握手和采样。下面的回调由板级代码实现。时钟返回单调毫秒，收发一次返回实际字节数，忙时返回 0，断链时返回负数。写回调必须在返回前复制已接受的数据。不要向这条调试链路混入 printf。

```c
#include "smartcar_port.h"

extern const uint8_t smartcar_build_id[16];
extern volatile uint32_t debug_counter;
extern uint32_t board_ms(void *);
extern int board_rx(void *, uint8_t *, size_t);
extern int board_tx(void *, const uint8_t *, size_t);

bool debug_start(uint64_t boot_id)
{
    static agent_memory_range_t ram;
    static smartcar_port_t config;
    uintptr_t p = (uintptr_t)&debug_counter;
    if (!p || p > UINT32_MAX - sizeof(debug_counter)) return false;
    ram = (agent_memory_range_t){(uint32_t)p, (uint32_t)(p + sizeof(debug_counter)), false};
    config = (smartcar_port_t){
        .mode = SMARTCAR_UART, .millis = board_ms,
        .uart_read = board_rx, .uart_write = board_tx,
        .build_id = smartcar_build_id, .boot_id = boot_id,
        .ranges = &ram, .range_count = 1
    };
    return SmartCar_Start(&config);
}
```

初始化完成后调用一次 `debug_start`，传入本次上电稳定、下次启动会变化的非零标识。失败时停止调试调度。成功后在同一个主循环或任务里频繁调用 `SmartCar_Poll()`。收发缓冲、DMA 所有权及中断同步由应用处理。

| 物理链路 | 应用模式 | 网关设置 |
| --- | --- | --- |
| UART | `SMARTCAR_UART` | 选 UART，使用 8N1，波特率与板级配置一致 |
| USB CDC | `SMARTCAR_CDC` | 选 USB CDC，沿用原有 Agent v2 帧格式 |

两种模式共用 `uart_read` 与 `uart_write`，板级回调只收发字节。UART 由本端口自动在 v2 原始头和负载后附加小端 CRC-16/CCITT-FALSE，再执行 COBS 编码并以 `00` 结尾。缺失或错误的 CRC 会让整帧被丢弃。USB CDC 保持原有 COBS 编码，不附加 UART 的 CRC。两端需选择相同模式，驱动层不要再次加校验或分帧。

## 裸机与 RTOS

本包不创建任务或线程。车控代码只需按原有方式更新普通变量，无需向调试队列投递。调试端根据已配置的采样周期或读请求访问允许的 RAM。共享变量的同步与缓存一致性由应用负责。

- 裸机在主循环中频繁调用 `SmartCar_Poll()`，每次完成一轮有界的收发和协议处理。
- 使用 RTOS 时由已有的通信任务独占轮询和 SPI 槽位操作。其他任务和中断不要重入。中断只搬运字节或通知传输完成。
- 所有回调都应立即返回，禁止等待硬件空闲或队列腾出空间。串口可分次接受数据，忙时保留尚未发完的帧。板级接收缓冲溢出时清空该缓冲并返回负数，让链路重新握手。
- 内部发送队列有界，完整帧之间优先发送控制应答。控制队列空间不足时暂缓处理新命令。采样队列满时本次新帧提交失败，不覆盖已排队的数据。开启统计后可检查各通道的丢帧计数。持续拥塞时应降低采样频率或减少采样项。

## SPI 从机

将模式选为 `SMARTCAR_SPI`。Linux 网关作为主机提供时钟。使用模式 0、高位先行。每个片选周期全双工交换 `SMARTCAR_SPI_SLOT_SIZE`（512 字节）。在前台调用 `SmartCar_SpiPrepare(tx)` 后启动传输，片选释放后在前台调用 `SmartCar_SpiComplete(rx, 实际字节数)`。失败也会消耗已准备的槽位。中断只搬运数据，主循环继续轮询。SPI 在槽位层独立校验 CRC。请求槽的负载为空或恰好包含一帧以 `00` 结束的 Agent v2 COBS 数据，响应槽可以合并多帧。此处不附加 UART 的帧内 CRC。响应最早在下一次片选时出现，驱动应为从机留出准备时间。断链时停止 DMA、清空硬件队列，在前台调用 `SmartCar_Reset()` 后重新握手。

## 索引与安全开关

- 在应用的只读节中定义唯一的非零 `const uint8_t smartcar_build_id[16]`。每次构建从实际源码和构建选项生成，确保链接器保留该符号。保存带 DWARF 的最终 ELF 或 AXF。导入电脑 Host 后核对设备、构建号和索引，再绑定。标注保存在网关侧。
- Agent 使用 32 位地址，只访问允许区间内对齐的 1、2、4 字节标量。区间右端不包含在内。先保持 `writable=false`，仅为验证过的调参变量明确开放写入。使用与实际芯片匹配的网关内存配置。
- 统计和应用触发可分别通过编译宏 `AGENT_ENABLE_STATS=1`、`AGENT_ENABLE_TRIGGER=1` 启用。应用与库须使用相同宏。触发默认关闭，开启后还需在握手前注册 `Agent_SetTriggerHandler`。回调只检查联锁并投递到有界队列，执行前再检查一次。超时不要自动重发。
- 日志、参数 Flash 和图像依赖完整源码中的可选模块和板级资源。精简包不提供这些接口的实现。如需这些功能，请使用同版本源码工程。
