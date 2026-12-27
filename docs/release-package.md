# 构建与校验总发行包

在仓库根目录运行 `python tools/package_release.py`，默认只生成 `dist/smartcar-debug-1.3.0.zip`。命令完成后打印整个 ZIP 的 SHA-256 和路径。无需预先编译固件、制作 wheel 或打包 VSIX。版本分别取自 `pyproject.toml` 和 `vscode-extension/package.json`。

| 解压目录 | 内容 | 使用方法 |
| --- | --- | --- |
| `MCU/` | `smartcar_port.c`、`smartcar_port.h`、接入说明 | 将一个 C 文件加入现有工程，按说明接入板级时钟、通信与允许访问的 RAM |
| `Gateway/` | 电脑和 Linux 共用的 Python wheel、网页、配置与服务模板、最小 Linux 同机示例 | 按目录内的 README 安装，先使用模拟 Host，再按项目选 USB CDC、UART、SPI、同机或双设备配置 |
| `VSIX/` | 一个可安装的扩展包和说明 | 在 VS Code 中使用“从 VSIX 安装”，选择该目录中的文件 |

## 构建环境

使用 Python 3.11 或更高版本。构建环境需预先安装 pip、setuptools 和 wheel 构建支持。新环境可先执行 `python -m pip install "setuptools>=70.1" wheel`。正式打包不访问包索引，也不会安装网关依赖。用户安装网关时仍需取得与目标架构兼容的依赖，Linux SPI 还需要 `spi` 可选依赖和正确的设备权限。

```sh
python tools/package_release.py
python tools/package_release.py --verify dist/smartcar-debug-1.3.0.zip
python -m unittest -v tests.test_release_package
```

- 用 `--output-dir 目录` 更改输出位置。相对路径以仓库根目录为基准。已有同版本文件时默认中止。指定 `--overwrite` 后，只有新包构建和校验都通过才会替换该文件。
- `--verify` 使用当前检出的源码核对三部分内容、wheel 的 RECORD、VSIX 清单和嵌套文件范围。此检查不替代对发布者身份的验证。接收方应将 ZIP 哈希与可信发布渠道给出的值比较。
- 使用相同的源码和构建工具版本可重复生成相同的包。更换 Python、setuptools 或压缩库版本可能改变 wheel 元数据或压缩结果。请以同次构建的输出及其哈希为准。

## 维护和验证

`tools/release/runtime.txt` 逐项列出可进入 wheel 和 VSIX 的源文件。新增模块或网页资源时同步维护该清单。构建器只在临时目录调用现有 Edge 和 VSIX 打包入口。它不会递归收集工作区配置、密钥、测试结果或已有发行文件。

MCU 包由 `E18/code/core` 的 Agent v2 核心与 `E18/code/port/stream` 自动合并。支持带 CRC-16/CCITT-FALSE 的 UART、保留原有帧格式的 USB CDC、Linux 主机与 MCU 从机间的 512 字节 SPI 槽位、握手、采样、受限读写、统计及可选应用触发。触发默认关闭。变量索引仍需对应构建的带 DWARF 的 ELF 或 AXF。日志、参数 Flash 和图像保留在完整源码工程中。该包不含厂商 SDK、板级启动文件、完整工程或预编译固件。

专项测试使用本机 GCC 或 Clang、模拟 RAM 和管道，覆盖 UART 损坏帧、USB CDC 兼容及 SPI 槽位，不连接实物。另用隔离的 Python 环境核对仅安装 wheel 时的 MCP 工具发现与停用行为。Linux 下可再用 make 构建解压后的同机示例。缺少编译器、打包工具或 Linux 环境时会跳过相应测试，发布前应在具备条件的环境补齐。编译与模拟通过不能替代实板的引脚、电平、DMA、链路吞吐及联锁验证。

完整工程和板级实现参考[移植指南](porting/README.md)。插件的导入流程和授权说明见[扩展接入文档](../vscode-extension/MCP-接入与授权.md)。
