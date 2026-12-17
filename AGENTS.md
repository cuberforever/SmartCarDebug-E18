## MCP 联动维护

修改变量监听、LOG、方案分组、设备会话、权限或网关接口时，同时检查 MCP 是否需要调整。

- 核对 `gateway/smartcar_debug/mcp_tools.py` 的工具参数、返回值、校验和错误处理，以及 `mcp_server.py` 的使用说明。保持 AI 限时订阅、人工监听、共享分组和 RAM 写权限相互独立。
- 涉及共享状态时，检查本机 Host 和远程 Edge，覆盖会话切换、版本冲突和无关字段保留。用模拟设备验证写操作。
- 同步维护 `tests/test_mcp.py`、相关专项测试、`docs/后端-P2-接口说明.md` 和 `vscode-extension/MCP-接入与授权.md`。新增工具后，用新启动的 stdio 进程核对 `tools/list` 和实际调用。

## 固件移植

先读 [AI 移植任务单](docs/porting/AI.md) 和 [端口契约](docs/porting/README.md)。新增板卡从 `python E18/tools/new_port.py <board>` 开始，只选择一个 `E18/code/port/<board>`。平台相关实现放在该目录，启动和链接接线留给目标应用。保持 `E18/code/core` 与已有端口不变。默认关闭未实现的功能，不能通过扩大地址白名单绕过绑定失败。区分主机测试、目标构建和真机验证。
