# 单线程发送队列示例

`agent_loop.c` 仅演示单核轮询时的控制与采样队列。它自己实现 `Agent_PortSubmit`，不能与其他端口同时链接。新工程请从[完整的轮询模板](../../docs/porting/README.md)开始，按需将排队策略放到自己的 `Board_Submit`。
