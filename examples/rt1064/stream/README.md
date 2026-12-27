# RT1064 的 UART 与 SPI 从机接线

这是可选的接线示例。默认 E18 USB 工程继续由 `command_task` 解析命令、`sample_task` 按订阅读取变量、`tx_task` 独立发送。车控任务只更新普通业务变量，无需逐项调用上报函数。接入前确认共享数据的原子性、可见性和缓存一致性。

## 单独工程

使用仓库中的 `libraries/sdk/drives/fsl_lpuart.c`、`fsl_lpspi.c` 和匹配的 SDK、启动文件、时钟及中断向量。将 `E18/code/core/agent.c`、`E18/code/port/stream/smartcar_port.c` 与本目录 `rt1064_stream.c` 加入工程，并添加对应头文件目录。不要同时链接默认 `port/rt1064` 或其他 Agent 端口。具体外设、IOMUX、Daisy、信号电平、时钟根、IRQ 优先级、CS 边界检测和链接地址由应用确定，本示例没有指定任何引脚。

`smartcar_port_t` 由应用提供 `millis`、构建标识、非零启动标识、内存窗口和可选的地址映射回调。详见[通用端口](../../../E18/code/port/stream/README.md)。两个启动函数会设置传输类型。初始化成功后，在裸机前台或一个独占的 RTOS 通信任务中调用 `SmartCar_Poll()`，它同时运行协议、周期采样和发送调度。中断只处理外设或唤醒该任务，不要在 ISR 或另一个任务中重入 Agent。

## LPUART

调用 `RT1064_StreamUartStart(base, root_hz, baud, &port)`。`root_hz` 是所选 LPUART 实际输入时钟，不应直接填 CPU 主频。独占此 UART，使用 8N1 和 `SMARTCAR_UART`，包括 HELLO 在内的全部帧都由通用端口在 COBS 编码前加入 CRC-16/CCITT-FALSE 小端校验。网关选择实体 UART，不能用无额外校验的 USB CDC 模式。不要混入调试打印或并行收发驱动。示例轮询硬件 FIFO，短写由通用端口继续发送，帧错或溢出清空缓冲并要求重新握手。

轮询间隔须小于 FIFO 被填满的最短时间，估算为 `可用字节数 × 10 / 波特率` 秒，并预留调度余量。高速串口或 RTOS 调度无法满足时，可将 `uart_read` 和 `uart_write` 替换为板级环形缓冲区接口，由中断或 DMA 搬运数据并通知同一个通信任务。当前示例没有启动 DMA。

## LPSPI 从机

1. 为 `fsl_lpspi.c` 和 `rt1064_stream.c` 统一定义有限的 `SPI_RETRY_TIMES`，例如 `50000U`。仓内 SDK 的 `LPSPI_SlaveTransferNonBlocking` 在预装 FIFO 时仍可能等待，默认值 0 表示无限等待。示例对小于 2 的值拒绝启动。该值为循环次数，必须根据实际外设时钟验证。
2. 调用 `RT1064_StreamSpiStart(base, pcs, &port)`。`pcs` 必须与实际复用一致。配置为模式 0、8 位、MSB 先行、低有效 CS。确认所选 `LPSPIx_IRQHandler` 转发至 SDK 的 `LPSPIx_DriverIRQHandler`，避免与其他驱动争用。SDK 非阻塞接口会启用对应 IRQ。
3. CS 保持高电平。前台调用 `SmartCar_Poll()` 和 `RT1064_StreamSpiArm()`，后者成功才允许主机拉低 CS。主机每次连续交换 512 字节，下一槽才能取得本次请求的响应。空闲等待时继续轮询。用 READY 信号或实测可靠的片选间隔确保主机等待重新预装。
4. 板级独立捕获 CS 上升沿和本次实际时钟数。`RT1064_StreamSpiDone()` 仅表示 SDK 字节计数完成或出错，不能证明整槽恰好位于一次 CS 中。正常满槽时先允许末次 FIFO 中断完成，等待必须有界。短槽无需等待不存在的回调。CS 上升后由同一个前台任务调用一次 `RT1064_StreamSpiEnd(clocked_bytes)`。超时、非整字节或无法确认边界时传 0，禁止把下一次 CS 的数据补到上一槽。
5. 未完成或错误事务会中止并恢复从机配置。拒绝的命令不自动重发。处理后重新轮询、预装、通知主机。断链时撤销 READY，停止主机时钟并对已预装的槽调用 `RT1064_StreamSpiEnd(0)`，随后执行 `SmartCar_Reset()`。改用 DMA 时，板级还需保证缓冲区所有权、对齐和 D-cache 清理与失效。

## 已核验范围

已使用 Arm Compiler 6.24、Cortex-M7、C99 和仓内两个实际 SDK 驱动完成编译与可重定位链接，检查了 Agent 和外设接口符号。没有烧录或连接板卡。引脚、电平、时钟、FIFO 容量、CS 捕获与最高可用吞吐仍须在目标硬件上验证。
