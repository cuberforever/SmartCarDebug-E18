# SmartCar Agent 移植指南

[AI 接手任务单](AI.md) · [RT1064 参考实现](../../E18/code/port/rt1064) · [轮询端口](../../E18/code/port/template) · [协议定义](../../protocol/agent-v2.txt)

## 目录和调用方向

| 位置 | 负责内容 | 新平台要做什么 |
| --- | --- | --- |
| `E18/code/core/` | COBS、v2 帧、会话、订阅、采样、标量命令、LOG 与图像编帧 | 原样编译 |
| `core/flash/` | 参数记录、CRC、读回校验 | 需要持久化时接入底层存储 |
| `port/<board>/` | 调度、链路、内存、身份、时钟、驱动和配置 | 每个目标选择一个目录 |
| 目标应用 | 启动文件、链接布局、SDK、时钟和业务 | 添加库，调用启动入口，裸机循环轮询 |
| 串口所属网关 | ELF 架构、访问区间、Build ID 核对 | 自定义芯片传入端口 JSON |

应用调用 `Agent_PortStart`，端口初始化核心并把字节交给 `Agent_RxBytes`。核心通过 `Agent_PortSubmit` 交回完整编码帧。网关的 `agent_protocol.py` 是主机侧协议实现。板卡实现不要重复打包 COBS，也不要向同一数据流插入 printf。

## 先跑无需硬件的测试

在仓库根目录执行。Windows 上使用 MinGW 时将工具目录加入 PATH，并在配置命令中添加 `-G "MinGW Makefiles"`。CMake 3.20+ 可直接使用下面的 ctest 命令。

```sh
cmake -S E18/code -B build/host -DSMARTCAR_PORT=template
cmake --build build/host --config Debug
ctest --test-dir build/host -C Debug --output-on-failure
```

[port_smoke.c](../../E18/code/tests/port_smoke.c) 使用独立的模拟 RAM，覆盖分段 HELLO、ACK/CAPS、允许和拒绝的写入、6 秒会话超时及断链。它不验证真实收发时序。`template` 只为主机测试提供模拟实现，新板从下述脚本生成。

## 建立目标工程

```sh
python E18/tools/new_port.py my_board
cmake -S E18/code -B build/my_board -DSMARTCAR_PORT=my_board
cmake --build build/my_board
```

第二条命令只配置库，最后一条可验证骨架能生成静态库。交叉编译时在全新的构建目录传入目标工具链文件。生成器不会覆盖已有目录。先完成 `board.c` 中的函数，再把 `Board_Init` 改为按真实初始化结果返回。保留 `board.h` 作为本端口内部接口。

已有 CMake 应用可以直接接入，假设 `firmware` 是目标可执行文件，`board_sdk` 是提供头文件和驱动的目标。

```cmake
set(SMARTCAR_PORT my_board)
add_subdirectory(path/to/SmartCarDebug-E18/E18/code agent-build)
target_link_libraries(smartcar_agent PRIVATE board_sdk)
target_link_libraries(firmware PRIVATE smartcar_agent)
```

Keil、IAR、CMSIS 或厂商 IDE 手动添加 `core/agent.c`、`core/agent_log.c`、`core/agent_image.c`、`core/flash/parameter_store.c`、`core/flash/flash_store.c` 及选定 `port.cmake` 中的源。头文件路径为 `core`、`core/flash`、选中端口和 SDK。按端口的编译定义统一设置库和应用，轮询模板需要 `SMARTCAR_ENABLE_FLASH=0`。不要递归编译所有 port 或 tests。检查最终链接映射，尤其是未解析符号、堆栈和只读 Build ID。

```c
#include "agent_port.h"

int main(void)
{
    board_clocks_and_ram_init();  /* 替换为目标 BSP */
    if (!Agent_PortStart()) {
        board_startup_failed();  /* 不得继续调度 Agent */
        return 1;
    }
    for (;;) {
        Agent_PortRunOnce();
        application_step();      /* 有界、非阻塞 */
    }
}
```

RTOS 端口在调度器启动前创建任务，见 [RT1064](rt1064.txt)。启动失败可能已分配部分资源，不能直接循环重试。不要同时运行裸机和 RTOS 两条采样路径。

## 轮询端口契约

| 接口 | 实现与约束 |
| --- | --- |
| `Board_Init` | 初始化端口资源，清空旧队列。失败返回 false |
| `Board_Millis` | 单调毫秒计时，uint32_t 自然回绕。当前 CAPS 报告最小周期 1 ms，目标需验证实际调度能力 |
| `Board_ReadByte` | 非阻塞。1 表示读到字节，0 表示暂无数据，负值表示断链或溢出。故障时板级清理旧 RX/TX，模板重置会话 |
| `Board_Submit` | 成功返回 0，失败返回负值。完整复制后才能返回，禁止 DMA 引用核心栈指针。控制帧优先，不能用无限等待阻塞采样 |
| `Board_Identity` | 给出 16 字节构建标识、同次启动稳定的 64 位 boot 标识和端序，0 小端、1 大端 |
| `Board_Allowed` | 检查整个区间，按 write 区分权限。先判断起点，再用 length ≤ end − address 防溢出。默认拒绝外设、保留区、无效别名和未授权内存 |
| `Board_Read / Board_Write` | 只访问通过校验的 1、2、4 字节对齐标量。按目标端序传递原始字节。并发共享数据要解决原子性和缓存一致性 |

轮询端口每次最多读取 128 字节。`Agent_Poll` 同时处理会话和采样。只有所有核心调用都来自一个执行上下文时才可保留空锁。中断只搬运数据，环形队列本身仍需同步。RTOS 可直接实现 `agent.h` 的 `Agent_Port*` 接口，用 `Agent_Process(ms)` 和 `Agent_SampleV2(ms, us)` 分离命令与采样，单一上下文调用 RX 解析器。参考端口中的调度、优先级、DWT 和 USB 包长均为板级选择。

## 串口网关配置

当前 v2 仅支持 32 位地址，单个有效载荷最多 480 字节。新目标须保留带 DWARF 的 ELF/AXF，在只读节中导出唯一的 `const uint8_t smartcar_build_id[16]`，内容非零，与握手完全一致。建议链接前对核心、所选端口、应用、链接脚本和构建配置计算稳定指纹，排除生成头本身。链接后确认符号未被优化，并单独计算最终 ELF 的 SHA-256。Build ID 用于匹配构建，不提供设备认证。

复制端口内的 `gateway.json.example` 为 `gateway.json`。以下仅为格式示意，不能照抄地址。`arch` 取 ELF 的 e_machine 名称。`ram` 使用左闭右开的十六进制区间，互不重叠，范围不得超过 MCU 允许区间。Build ID 用 32 个小写十六进制字符，重编后同步。

```json
{
  "arch": "EM_RISCV",
  "build_id": "0123456789abcdef0123456789abcdef",
  "ram": [["0x80000000", "0x80000100"]]
}
```

```powershell
$env:SMARTCAR_PORT_PROFILE = (Resolve-Path E18/code/port/my_board/gateway.json).Path
python -m smartcar_debug --mode host --no-browser --data-dir ./_local/my_board
```

- 在实际打开串口的 Host 或 Edge 进程设置，远程转发时放在 Edge。一个进程使用一份配置。多种芯片同时运行请隔离进程、端口和数据目录。变更后重新启动对应进程。
- 未设置时使用 RT1064 的 RAM 范围以及专用 CDC 唤醒。自定义配置跳过额外的 DTR/RTS 翻转，串口驱动打开端口时仍可能改变控制线。切换回参考板前执行 `Remove-Item Env:SMARTCAR_PORT_PROFILE`。
- 配置缺失、区间不合法或 Build ID 不一致会拒绝连接。变量访问和 Flash 参数表解码复用同一范围。白名单只约束地址，不能替代板端写保护、索引读写属性及 MCP 授权。
- 这条路径使用现有串口 v2 数据流。若新增传输封装、CRC 或地址宽度，需另外验证网关传输实现。参考 [UART 原型](uart-mcu-port.md)、[SPI 原型](spi-mcu-port.md)、[AURIX 清单](aurix.txt) 和 [Edge 部署](orangepi-deploy-checklist.md)。

## 可选能力与验收

| 阶段 | 启用前需要完成 | 验收证据 |
| --- | --- | --- |
| 基础 | 链路、计时、锁、内存、身份 | 握手、断线重连、索引匹配、只读测试变量与越界拒绝 |
| 采样和写入 | 独立测试 RAM、读回、并发保护 | 多周期采样、拥塞丢弃计数、授权后写入及恢复，撤权后拒绝 |
| `AGENT_ENABLE_STATS` | `Agent_PortStats` 一致快照 | 超时、溢出和丢帧可观察 |
| `AGENT_ENABLE_LOG` | `agent_log.h` 中上下文、临界区、时钟与双队列接口，发送侧取出并确认，生成对应日志目录 | 分组和临时订阅并存、告警优先、重连不串会话 |
| `AGENT_ENABLE_PARAM_FLASH` | 解除 `SMARTCAR_ENABLE_FLASH=0`，实现 `FlashStore_PortInit/Data/Write`，预留整擦除单元，启动时恢复一次 | 先模拟损坏和越界，再验证冷启动、构建不匹配、读回及失败处理 |
| `AGENT_ENABLE_IMAGE` | 发布缓冲所有权、发送预算、`Agent_ImagePoll` | 发送完成后释放，控制流不被饥饿 |

模板有编译期保护。只在实现对应功能后修改新端口自己的保护条件和 `port.cmake`。新增不同协议能力时需要评审核心和网关。用板级分支改变现有线协议会破坏跨平台复用。
