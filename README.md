# 智能车调试工作台

**网关 1.3.0 · VS Code 扩展 1.9.0 · Agent v2**

[下载 1.3.0 总包](https://github.com/cuberforever/SmartCarDebug-E18/releases/download/v1.3.0/smartcar-debug-1.3.0.zip) · [USB CDC、UART 和 SPI 接入](docs/porting/mcu-links.md) · [打包与校验](docs/release-package.md)

总包只含三个目录。移植时将 `MCU/smartcar_port.c` 和 `.h` 加入现有工程，按同目录的说明接入时钟、收发和可访问 RAM。电脑与 Linux 板共用 `Gateway/` 里的 wheel。VS Code 从 `VSIX/` 安装插件。完整 RT1064 工程保留在源码仓。

在电脑上直连 USB CDC 或 UART，调试经 Linux 板中转的 MCU 或 Linux 车控程序。网页与 VS Code 共用设备会话、方案、分组、变量标注和调参授权。电脑可查看波形、图像、日志和录制记录，板端可按需开启本机触屏面板。

- [启动模拟设备](#启动模拟设备) 快速查看工作台，也可以选择 [Linux 部署方式](#选择部署方式)。
- [MDK 编译后导入](#mdk-编译后导入) 支持先在电脑查变量，再连接匹配的 MCU。
- [自动标注](#用电脑上的云模型标注变量) 在电脑 Host 上配置，可批量补全空白项。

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

已经安装好 Python 依赖时，Windows 也可以直接运行 `start-demo.cmd`。加 `--drive` 打开模拟触屏，或加 `--check` 只检查本地服务。Linux 可运行 `python3 examples/demo_host.py`。模拟设备不会驱动电机。

首次安装扩展可在仓库根目录运行 `python vscode-extension/package_vsix.py`。选择 VS Code 的“从 VSIX 安装”，打开生成的 `vscode-extension/elf-address-viewer-1.9.0.vsix`。安装插件和导入索引都不会烧录固件。

## 选择部署方式

| 场景 | 入口和操作 |
| --- | --- |
| Windows 或 Linux PC 直连 | 启动 Host，打开“连接与固件”，用同一串口入口选择 USB CDC 或 UART 8N1，核对在线设备的构建标识，导入并绑定匹配的 AXF 或 ELF |
| Linux 板接 UART 或 SPI | 选 [UART 模板](deploy/linux/uart.toml.example) 或 [SPI 模板](deploy/linux/spi.toml.example)。SPI 由 Linux 发时钟，MCU 为从机。实际速率和采样预算可在“连接与固件”查看 |
| Linux 板接 USB CDC | 使用 [edge.toml.example](deploy/linux/edge.toml.example) 和 [串口服务](deploy/linux/smartcar-debug.service)。RT1064 直接用默认设置，其他 32 位目标可用原有的 `SMARTCAR_PORT_PROFILE` 或按实际内存映射配置 `[serial_target]`，两种配置只选其一 |
| Linux 板同时运行车控程序和网关 | 参考 [demo.c](examples/linux/demo.c) 注册允许访问的变量，使用 [local.toml.example](deploy/linux/local.toml.example) 和 [同机服务](deploy/linux/smartcar-local.service)。连接后自动生成索引，显示注册编号 |
| 同板两个独立设备 | 使用 [双设备模板](deploy/linux/two-devices.toml.example) 和单个 [Edge 服务](deploy/linux/smartcar-debug.service)。电脑加入一次车端地址即可在“MCU”和“Linux”间选择。MCU 需独立的串口或 SPI 调试通道，Linux 程序通过私有 Socket 注册变量 |
| PC 远程调试 | 给 Edge 配置受信证书和独立配对凭据。在 PC Host 加入车端地址，选择对应车辆。触发指令仅限网关本机直接操作 |
| VS Code | 从本仓库生成 VSIX 并安装，在 SmartCar 侧栏选择设备。详见[安装与授权](vscode-extension/MCP-接入与授权.md) |

Linux 安装、运行、服务权限与龙芯适配边界见 [Linux 部署速查](docs/porting/orangepi.txt)。升级前停用旧进程并备份配置与数据。不要让新旧实例同时写同一个数据目录。

纯中转项目从 USB CDC、UART、SPI 中选一种，无需部署 Linux 车控程序。仅运行 Linux 车控的项目使用同机模板。双设备项目用一个进程、一个端口、一份配对配置，两台设备可以同时在线。切换不重建连接，两台各自保存监听、权限、标注和录制。车控程序占用的业务串口不能再分给调试网关。

## MDK 编译后导入

在 VS Code 打开并信任含有 CMSIS 或 Keil 工程的文件夹。新 AXF 或 ELF 写完后，默认通知一次。点击“导入”即可让电脑 Host 解析并保存变量索引。已编译好的工程可直接点侧栏“导入最新产物”。插件不会编译、烧录或自动切换设备。

| 编译时的连接状态 | 导入后的操作 |
| --- | --- |
| 没有连接设备 | 可以查变量和源码。插件为本工作区保留最近 8 份带构建标识的导入记录。之后选中匹配的 MCU 时，如需绑定会提示确认。若电脑 Host 无法启动，可选择“离线查看”，此时只在编辑器查看。 |
| 选中远程 MCU | 点“导入并同步到 …”把索引发往指定车端，AXF 留在电脑。固件匹配后再确认绑定。也可选择“仅导入电脑”。 |
| 选中本机 MCU | 固件匹配后确认绑定。设备握手时，所在网关若已有匹配索引，可能已自动恢复绑定。 |
| 选中 Linux 车控程序 | 程序自行注册变量，无需绑定 MCU 的 ELF。导入不会替换在线程序的变量表。 |

固件仍是旧版本时，当前绑定和监听保持原样。电脑 Host 和车端 Edge 都升级到 1.2.1 后，传输中途断线或换会话也会在车端保存前被拦截。设备离线、切换会话或 Host 重启后，旧通知不能继续操作车端。重复编译按文件内容去重。对 E18 的 CMSIS 构建，插件还会等待与 AXF 哈希一致的 LOG 索引。没有 VS Code 任务事件的外部构建只能根据文件更新判断，插件无法得知外部进程的退出码。

侧栏的“编译后”可将 `elfAddress.importAfterBuild` 改为 `ask`、`auto` 或 `off`。自动模式只导入电脑，向车端发送和绑定仍需确认。若工程有多个目标，可在 VS Code 设置中填写 `elfAddress.buildArtifact` 固定工作区内的文件。直接打开 E18 文件夹时可填 `out/E18/e18_freertos_debug/E18.axf`，从仓库根目录打开时在前面加 `E18/`。

## 用电脑上的云模型标注变量

只在电脑 Host 配置一次，网页和 VS Code 共用。板上 Edge 不读取模型环境变量。它保存相应设备的标注，无需访问模型服务。没有配置模型时，人工标注、导入和本地规则建议仍可使用。

1. 复制 [Host 配置模板](deploy/linux/host.toml.example) 到本机私有目录，例如 `_local/host.toml`。把 `data_dir` 换成原 Host 数据目录，按需要填远端 CA。将下列内容放在配置文件末尾，替换服务地址与模型 ID。服务需要兼容 Chat Completions 和 JSON 文本输出。

~~~toml
[annotation_ai]
enabled = true
base_url = "https://model.example.invalid/v1"
model = "your-model-id"
api_key_env = "SMARTCAR_AI_API_KEY"
allow_source = false
batch_size = 8
timeout_seconds = 60
json_mode = true
~~~

2. 在启动 Host 的账户环境中设置 `SMARTCAR_AI_API_KEY`。配置中只写环境变量名。PowerShell 7 可用下面的命令为当前终端临时输入密钥，输入时隐藏字符。敏感值不要写在代码、命令历史、工作区设置或截图中。

~~~powershell
$env:SMARTCAR_AI_API_KEY = Read-Host "模型 API Key" -MaskInput
python -m smartcar_debug --config _local/host.toml --check-config
python -m smartcar_debug --config _local/host.toml --no-browser
~~~

3. 也可以省略整个 `[annotation_ai]` 表，在启动进程的环境里设置 `SMARTCAR_AI_BASE_URL`、`SMARTCAR_AI_MODEL` 和 `SMARTCAR_AI_API_KEY`。有表时以该表为准，密钥仍按 `api_key_env` 取值。若已有 Host 占用端口，先正常停止旧进程再启动新配置，插件和网页连接到新进程即可。预检只检查配置和密钥是否可用，不请求模型，也不能确认服务商已接受密钥。
4. 在“变量浏览”打开“AI 变量标注”，或在 VS Code 执行 AI 标注命令。先用少量变量试运行。确认目标、模型、发送项及批数后才发起请求。默认仅补空白，跳过人工、导入和以往 AI 标注。取消自动保存可以先预览、再选取保存。两种模式均可能产生服务商费用。
5. 默认只发送批内编号、变量名、类型、源文件名和行号。源码片段还需配置 `allow_source = true` 并在本次操作中明确选择。仅环境变量方式可用 `SMARTCAR_AI_ALLOW_SOURCE=1`。不会默认上传工作区、实时值、固件地址、设备身份和完整路径。模型输出限于名称、说明、单位、标签及置信度，不修改 MCU 参数或控制车辆。
6. 每台 Host 同时只运行一个任务，每批 1–24 个变量，遇到认证失败、限流或超时停止，不自动重试。部分已保存项仍可查看。最近 8 个任务在进程内最多保留一小时，重启即失效。切换目标会让旧任务停止写入，切回后仍需重新发起。撤销只删除该任务创建且未被后来修改的修订。已保存的标注和修订历史独立于任务保留。

基址可写到 `/v1` 或完整的 `/chat/completions`。云端必须使用 HTTPS。服务商不支持 `response_format` 时设 `json_mode = false`，仍需模型按要求返回 JSON。回环测试服务默认只读取独立的 `SMARTCAR_AI_LOCAL_API_KEY`，避免误用云端密钥。可用 [本机模型状态接口](http://127.0.0.1:8765/api/v1/annotation-ai) 查看是否配置成功，默认端口为 8765。

## 触屏与车控接口

完整调试工作台在电脑 Host。板端 `edge_web = "off"` 可完全关闭网页，`"panel"` 只提供本机触屏，`"full"` 兼容旧工作台。双设备用 `panel_target = "linux"` 或 `"mcu"` 固定现场指令目标，电脑切换设备不会改变它。

1. 网关配置和车控程序默认都不开放真实发车。由应用编译启用 `AGENT_ENABLE_TRIGGER=1` 并在握手前调用 `Agent_SetTriggerHandler`，网关显式配置 `trigger_enabled = true` 及允许的指令。修改后重新启动相应进程、建立新会话。
2. 在车辆本机用回环地址打开 `/#drive`。核对设备后解锁，5 秒内点击一次发车。切换设备、离线、页面失焦或超时后重新解锁。调参控制权占用时不允许发送。
3. 回执只说明应用接收了请求。真实车控必须自行核对状态、联锁和急停，并处理执行结果。回执不明时先现场核实，网关和页面都不会自动重发。MCP、远程配对、RAM 和 Flash 权限均不授予触发权限。
4. 回执不明时，面板会标出待核实的原设备和指令，确认前暂停发送。同一标签页允许会话存储时，刷新或返回面板仍会保留提醒，不保存解锁凭据。禁止存储时提醒只保留在当前页面。换浏览器、另开标签页或关闭页面后，请先现场核对原车状态。

## 开发与验证

在另一个终端执行以下命令。扩展测试需要 Node.js，打包结果位于 vscode-extension 目录。

```powershell
.venv/Scripts/python.exe -m unittest discover -s tests
node --test vscode-extension/test/*.test.js
.venv/Scripts/python.exe vscode-extension/package_vsix.py
.venv/Scripts/python.exe vscode-extension/test/verify-vsix.py
.venv/Scripts/python.exe deploy/linux/package_edge.py
```

- [接口与部署文档](docs/README.md)涵盖设备连接、历史数据和变量标注。
- [MCP 接入与授权](vscode-extension/MCP-接入与授权.md)说明限时订阅、分组和参数写入权限。
- 固件使用 `E18/tools/build.ps1` 全量构建，依赖同级 `libraries/`。按 [RT1064 移植说明](docs/porting/rt1064.txt)核对构建身份后再绑定索引。仓库不包含已烧录镜像、设备凭证或运行数据。
