# 单线程收发与 RAM 窗口示例

新板建议先用[完整的轮询模板](../../docs/porting/README.md)。已有单线程主循环的目标可直接编译 `E18/code/core/agent.c`、`agent_loop.c` 和 `agent_direct.c`，添加 `E18/code/core` 与本目录的头文件搜索路径。这组文件自己实现七个底层接口，不能同时链接其他端口。

1. 由板级代码提供 `Agent_Board_TrySend`。能完整复制整帧时才返回 true，忙时立即返回 false。禁止异步持有队列内的指针。
2. 调用 `Agent_DirectStart`，传入生命周期覆盖整个会话的非重叠 RAM 窗口、16 字节构建标识和本次启动标识。窗口上界不包含在内，可分别设置只读或可写权限。不要在主机进程中直接解引用 MCU 地址。
3. 同一执行上下文先调用 `Agent_Loop_Poll(ms)`，再按顺序投递 `Agent_Loop_RxByte`。若返回 false，保留该字节，待发送队列腾出空间后重试。断链时清理底层收发缓存并调用 `Agent_Loop_Init()`。

控制和采样队列分开，控制应答优先。此示例不含 RTOS、DMA 同步和可选的图像、LOG、统计或 Flash 驱动。需要将队列策略用在生成器模板时，只移植其排队逻辑到 `Board_Submit`，保留模板自己的启动和收发入口。
