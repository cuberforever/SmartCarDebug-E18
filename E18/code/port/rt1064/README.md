# RT1064 + FreeRTOS + USB CDC

应用只调用 `Agent_PortStart()`。本目录的 `agent_port.c` 管理接收、发送、采样、队列、内存访问、时钟和固件身份。`app_usb.c` 对接逐飞 USB 驱动。`flash_store_rt1064.c` 实现存储，分区常量与 scatter 文件共享。

[完整构建、内存布局和核对命令](../../../../docs/porting/rt1064.txt) · [新板移植](../../../../docs/porting/README.md)

已验证 CMSIS 全量编译、链接、构建身份与日志目录生成。独立的 µVision 构建使用 AC6 6.19 编译、6.24 重链，详见上方附录。此版本未在硬件上运行。移植时使用自己的链接区间和时钟参数。
