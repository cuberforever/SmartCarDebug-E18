# 在电脑或 Linux 板上启动网关

使用 Python 3.11 或更高版本。以下命令从解压后的 `Gateway` 目录执行。Windows 使用 PowerShell，Linux 直接使用终端。电脑 Host 和板端 Edge 共用这一个 wheel。首次安装需要能取得 Python 依赖，离线环境请提前准备目标架构的依赖包。

## 电脑 Host

```powershell
python -m venv .venv
.venv/Scripts/python.exe -m pip install ./@WHEEL@
.venv/Scripts/python.exe -m smartcar_debug --mode host --demo --no-browser
```

打开 <http://127.0.0.1:8765/> 查看模拟设备。Linux 电脑用下节的安装命令，再运行 `.venv/bin/python -m smartcar_debug --mode host --demo --no-browser`。结束演示后去掉 `--demo`，按实际设备选择直连串口，或加入已配对的 Edge。用配置文件时在启动命令中加 `--config host.toml`。在启动它的终端按 Ctrl+C 结束前台 Host。

VS Code 插件会复用同一端口和配置的 Host。如果该端口没有服务，受信任工作区可以按需启动后台 Host。需要在终端自行控制启停时，请先按上面的命令启动。离线解析 ELF 或 AXF 只依赖已安装网关的 Python，无需启动 Host。

## Linux 板

```sh
python3 -m venv .venv
.venv/bin/python -m pip install ./@WHEEL@
```

按项目从 `deploy/linux/` 复制一份配置到自己的目录。填入实际设备路径、速率和可写的数据目录。板端默认使用回环地址进行验证，对电脑开放前配置局域网地址、可信 TLS 证书及独立配对凭据。不要将私钥或令牌写回发布目录。

| 用途 | 配置模板 |
| --- | --- |
| USB CDC 中转 | `edge.toml.example` |
| UART 直连 | `uart.toml.example` |
| Linux SPI 主机接 MCU 从机 | `spi.toml.example` |
| 同一块板上的 Linux 程序 | `local.toml.example` |
| MCU 和 Linux 程序同时运行 | `two-devices.toml.example` |

UART 和 USB CDC 请按物理链路选择相同的网关与 MCU 模式。UART 两端使用相同的波特率和 8N1，固件须支持 UART 的 CRC-16/CCITT-FALSE 校验。USB CDC 沿用原有帧格式。两种模式不能直接互换。

使用 SPI 时在 Linux 目标环境安装可选依赖 `.venv/bin/python -m pip install './@WHEEL@[spi]'`。核对设备节点、权限和 512 字节槽位配置。以复制并编辑后的 `edge.toml` 为例，先检查配置，确认后再启动。

```sh
.venv/bin/python -m smartcar_debug --config edge.toml --check-config
.venv/bin/python -m smartcar_debug --config edge.toml --no-browser
```

无屏中转选 `edge_web = "off"`。触屏选 `"panel"`，在板端本机打开 `http://127.0.0.1:8765/#drive`，启用 TLS 时使用 HTTPS。触发默认关闭，实际车辆必须有应用联锁。systemd 模板中的账户、安装路径、配置路径和串口或 SPI 权限需与部署机器一致。

### 可选的同机 Linux 示例

已安装 C 编译器和 make 时，执行 `.venv/bin/python examples/linux/run_demo.py --port 0 --edge-web full`。示例只在本机回环地址运行，按输出的地址查看自动注册的变量，按 Ctrl+C 退出。接入已有程序时显式登记允许访问的变量，进程与 Edge 使用同一非 root 用户和私有 Unix Socket。同机程序不需要绑定 MCU 的 ELF。
