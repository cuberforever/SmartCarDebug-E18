# 上位机回归测试

## 1.3.0 验证入口

UART、SPI、USB CDC 和发行包专项在仓库根目录运行。实体链路使用临时 C 程序、管道和 Linux 伪终端，不访问实车。

```sh
python -m unittest discover -s tests -p "test_*stream*.py"
python -m unittest discover -s tests -p test_mcu_links.py
python -m unittest discover -s tests -p test_release_package.py
```

请在 Python 3.11+ 的虚拟环境中安装本仓库（`python -m pip install -e .`），再从仓库根目录执行。固件用例需要 C 编译器，Linux 同机测试还使用 make、OpenSSL、Unix socket 和伪串口。下列测试使用临时数据目录、模拟设备和无电机示例。

~~~sh
python -m unittest discover -s tests -v
node --test vscode-extension/test/*.test.js
python vscode-extension/package_vsix.py
python vscode-extension/test/verify-vsix.py
python deploy/linux/package_edge.py
~~~

- `test_chip_profile`、`test_agent_transport`、`test_firmware_agent` 验证配置、握手、采样恢复、C 接口和内存边界。
- `test_edge_targets`、`test_linux_agent`、`test_triggers` 覆盖同板两台设备的隔离、临时 HTTPS 配对、会话切换、索引传输中断与 5 秒单次触发。真实车辆的执行联锁须在车控程序中另行验证。
- `test_annotation_ai` 使用本地测试服务校验模型请求、响应、空白项补全、跳过和撤销。无需真实模型密钥。
- `test_mcp`、`test_mcp_extended_tools`、`test_mcp_permissions` 验证独立 stdio 进程、临时订阅和授权边界。
- 插件的 `build-*.test.js` 覆盖产物识别、任务返回码、重复事件、离线保存和远端同步确认。

未经编译的源码仓库没有 AXF 文件。依赖该文件的测试会明确跳过。先按照 [E18 构建入口](../E18/README.md) 生成文件即可验证完整导入流程。

当前仓库内的 P0 回归使用标准库 `unittest` 和 FastAPI `TestClient`，不需要真实
串口或香橙派。测试读取当前 `E18/out/E18/e18_freertos_debug/E18.axf`，覆盖：

- 配置预检：Host/Edge、监听、数据目录、TLS/CA、配对哈希、串口占位值；
- `--check-config` JSON 输出；
- 本机 A 路径 Host 解析 AXF；
- Edge 未配对/错误密钥/跨源拒绝、配对导入与重复导入复用解析；
- 可移植索引导入不触发 Edge 解析（C 路径的索引同步部分）；
- health 的实例/版本/配置/CA/托管状态字段；
- Edge 托管串口失败状态与 `managed/recover`。

运行（从仓库根目录，使用装有 fastapi/httpx/pyserial/pyelftools 的 Python 3.11+）：

```powershell
$env:PYTHONWARNINGS = "ignore"
python -m unittest tests.test_p0_gateway -v
```

当前 Python 环境没有 `pytest`，测试只依赖 `unittest`。测试以临时目录隔离数据库，
不修改用户 Host 数据目录；`E18.axf` 缺失时相关测试会跳过。香橙派到位后的真实
B/C 远程会话、TLS 和 UDP 仍属于 R1 验收，不由这些测试代替。
