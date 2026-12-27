# MCU 通用端口

在 UART、USB CDC 和 SPI 从机中选一种。代码不依赖厂商 SDK，不配置引脚、中断、DMA 或电机。库内没有线程或堆分配，所有 `SmartCar_*` 函数都由同一主循环或任务调用。中断只搬运字节或投递完成通知。

使用 RTOS 时让一个通信任务独占此端口。Agent 按订阅周期直接读取普通变量，车控任务只更新业务状态，无需主动逐项上报。默认 E18 USB 工程保留独立的命令、采样和 TX 任务，使用自己的板级端口。

## 接入

源码仓直接编译 `E18/code/core/agent.c` 和本目录的 `smartcar_port.c`，头文件路径为 `E18/code/core` 和本目录。使用 CMake 时在引入 `E18/code` 前设置 `SMARTCAR_PORT=stream`，链接 `smartcar_agent`。使用合并后的 MCU 小包时只添加包内 `smartcar_port.c` 和 `smartcar_port.h`。同一程序只链接一种端口。

```c
#include "smartcar_port.h"

/* 由项目生成并保留在 ELF 只读节中。 */
extern const uint8_t smartcar_build_id[16];
extern uint32_t board_ms(void *context);
extern int board_receive(void *context, uint8_t *dst, size_t capacity);
extern int board_send(void *context, const uint8_t *src, size_t length);

bool start_debug(uint64_t boot)
{
    const smartcar_port_t p = {
        .mode = SMARTCAR_UART, .millis = board_ms,
        .uart_read = board_receive, .uart_write = board_send,
        .build_id = smartcar_build_id, .boot_id = boot
    };
    return SmartCar_Start(&p);
}
```

完成板级初始化后调用一次 `start_debug`，成功后在主循环频繁调用 `SmartCar_Poll()`。`millis` 提供允许回绕的单调毫秒计数。启动标识非零，同次启动重连保持不变。构建标识是链接前生成的 16 字节非全零值，必须与本次 ELF 和网关绑定的索引一致。换版后重新构建并导入。配置结构按值复制，所引用的对象须长期有效。

示例默认只允许握手。按本板的链接布局添加 `.ranges` 和 `.range_count`，最多 32 个不重叠的 `agent_memory_range_t`，字段依次为 32 位起始地址、排他上界、是否可写。只开放单独的测试变量，先设只读，拒绝外设、保留区和来源不明的地址。仅允许完整落入单个窗口且自然对齐的 1、2、4 字节标量。默认按本机端序直接访问 RAM。需要虚拟地址时成对提供 `.read` 和 `.write`，白名单仍然生效。共享变量的同步与缓存一致性由板级负责。

## UART 和 USB CDC

实体 UART 设置 `SMARTCAR_UART`，使用 8N1，两端波特率一致，按电平要求连接 TX、RX 和地。每一帧都带 CRC，包括最初的 HELLO、应答和采样。先对原始 Agent v2 的 6 字节头和有效负载计算 CRC-16/CCITT-FALSE（初始值 `0xffff`、多项式 `0x1021`、不反射、无末尾异或），低字节在前追加两字节校验，再整体 COBS 编码并补 `00`。v2 长度字段不包含 CRC。坏帧、超长帧和缺少校验的旧帧静默丢弃，下一次 `00` 后恢复接收。CRC 用于传输检错，无法验证发送者身份。

USB CDC 设置 `SMARTCAR_CDC`，复用同一对非阻塞回调，保持原有的裸 Agent v2 COBS 字节流，不追加 UART 校验。两种模式均禁止混入 SLIP 和调试文本。网关必须选择匹配的传输模式。

两个回调立即返回实际复制的字节数，0 表示暂时忙，负数表示丢链或溢出。发送允许部分接受，必须在返回前复制该部分，不能让 DMA 持有传入指针。可用 RX 中断填充板级环形缓冲区，主循环的 `uart_read` 再取出。溢出时清空板级缓存并返回负数。发送端保留未发完的帧，完整帧之间控制应答优先。每次轮询最多读取 64 字节，按波特率和主循环最坏延迟留足缓存。

## SPI 从机

改用 `SMARTCAR_SPI`，不需要两个 UART 回调。Linux 作主机，模式 0、8 位、MSB 先行，连接 SCLK、MOSI、MISO、CS 和地。每次 CS 只交换一个 512 字节全双工槽。固件和主机必须为从机准备下一槽留出时间，必要时用就绪线或限制轮询频率。

1. 在前台调用 `SmartCar_SpiPrepare(tx)`。返回 true 后，用板级驱动预装该 512 字节缓冲区，同时准备等长 RX。直到完成前不要再准备第二次。
2. CS 拉高后，中断只记录实际传输字节数和缓冲区所有权。完成 DMA 缓存维护后，在前台调用一次 `SmartCar_SpiComplete(rx, actual)`。短事务也要上交实际长度。每次准备的响应只发一次，失败不自动重发。
3. 调用 `SmartCar_Poll()` 并准备下一槽。等待主机时也要轮询，让采样和超时继续运行。空槽只提供时钟，不延长 6 秒命令会话。

主发槽只容纳一条完整 Agent 帧或空负载，从发槽按控制优先合并完整帧，剩余部分补零。MOSI 上的请求最早在下一次 CS 出现在 MISO。序号独立递增并允许 16 位回绕，重复或过旧的事务被丢弃。合法新 HELLO 可重新建立基线。断链时先停 DMA 并清空板级收发缓冲区，再调用 `SmartCar_Reset()` 重新握手。

## 验证

在源码仓根目录执行 `python -m unittest tests.test_firmware_stream`。或用 `cmake -S E18/code -B build/stream -DSMARTCAR_PORT=stream`、`cmake --build build/stream` 和 `ctest --test-dir build/stream -C Debug --output-on-failure` 运行主机自测。`stream_demo uart` 模拟带 CRC 的实体串口，`stream_demo cdc` 使用裸 v2，`stream_demo spi` 每次读写完整槽。三者都使用标准输入输出和模拟 RAM。小包也可用 `cc -std=c99 -I. smartcar_port.c stream_smoke.c -o smoke` 编译随包自测文件（若已提供）。

以 Arm Compiler 6.24、Cortex-M7、`-Oz` 和默认关闭的可选能力编译，`agent.c` 和 `smartcar_port.c` 的对象文件静态 RAM 分别为 936 和 1,536 字节，共 2,472 字节。UART 校验共增加 508 字节，其中 492 字节用于整帧暂存和计数，原有 4 个控制槽和 4 个采样槽各增加 2 字节。该数字不含栈、板级 FIFO、DMA 或 SPI 的收发缓冲区。不同 ABI 和链接配置请以本工程的 map 文件为准。

可统一定义 `AGENT_ENABLE_STATS=1` 打开统计。触发默认关闭，选择 `AGENT_ENABLE_TRIGGER=1` 后仍须在 HELLO 前注册应用回调并检查联锁。此端口未实现 LOG、图像或 Flash。主机验证不能确认实际电平、吞吐、DMA 时序或板上权限。
