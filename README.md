# 智能车调试工作台

仓库包含 RT1064 固件、Host 与 Edge 网关、浏览器工作台和 VS Code 扩展。请配套使用本仓库的各端代码。新建数据目录后，在网关中创建方案和共享分组。旧版 VS Code 本地标签和扁平监听列表不会自动转为分组。

## 第一次接手

| 任务 | 从这里开始 |
| --- | --- |
| 给 AI 分配移植任务 | [AI 接手指南与任务模板](docs/porting/AI.md) |
| 换 MCU 或接入已有工程 | [移植指南](docs/porting/README.md) · [轮询模板](E18/code/port/template) |
| 编译 RT1064 参考工程 | [E18 构建入口](E18/README.md) · [硬件与内存布局](docs/porting/rt1064.txt) |
| 配置上位机和车端 | [网关接口](docs/README.md) · [Edge 部署](docs/porting/orangepi-deploy-checklist.md) |

固件库位于 `E18/code`。`core/` 负责协议、会话、采样和通用存储，`port/<板名>/` 负责芯片、时钟、通信和存储驱动。每个固件目标只选择一个端口。RT1064 使用 FreeRTOS，裸机可以从单线程轮询模板开始。

先在电脑上验证协议，再创建新端口。需要 CMake、C11 编译器和 Python 3.11+。以下命令在仓库根目录执行，目标目录已存在时生成器会退出。

```powershell
cmake -S E18/code -B build/host -DSMARTCAR_PORT=template
cmake --build build/host --config Debug
ctest --test-dir build/host -C Debug --output-on-failure
python E18/tools/new_port.py my_board
```

模板的测试使用模拟 RAM。生成的 `my_board` 默认拒绝启动和内存访问，完成板级实现后才能接入。当前协议地址宽度为 32 位。使用其他芯片前请阅读[串口网关配置](docs/porting/README.md#串口网关配置)。

## 启动模拟设备

使用 Python 3.11 或更高版本，在仓库根目录执行以下 PowerShell 命令。

```powershell
python -m venv .venv
.venv/Scripts/python.exe -m pip install -e .
.venv/Scripts/python.exe -m smartcar_debug --mode host --demo --no-browser --data-dir ./_local/host
```

打开 [本机工作台](http://127.0.0.1:8765/)，选择 demo-a 或 demo-b。手动监听只在当前会话生效，持久监听通过方案中的共享分组管理。

## 开发与验证

在另一个终端执行以下命令。扩展测试需要 Node.js，打包结果位于 vscode-extension 目录。

```powershell
.venv/Scripts/python.exe -m unittest discover -s tests
node --test vscode-extension/test/*.test.js
.venv/Scripts/python.exe vscode-extension/package_vsix.py
```

- [接口与部署文档](docs/README.md)涵盖设备连接、历史数据和变量标注。
- [MCP 接入与授权](vscode-extension/MCP-接入与授权.md)说明限时订阅、分组和参数写入权限。
- 固件使用 `E18/tools/build.ps1` 全量构建，依赖同级 `libraries/`。按 [RT1064 移植说明](docs/porting/rt1064.txt)核对构建身份后再绑定索引。仓库不包含已烧录镜像、设备凭证或运行数据。
