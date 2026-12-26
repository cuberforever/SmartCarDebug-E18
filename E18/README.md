# E18 固件

这里包含可复用的 [Agent 库](code) 和使用逐飞 SDK、FreeRTOS、USB CDC 的 RT1064 示例。新板只接入库即可，目标工程继续负责启动文件、时钟、链接脚本、SDK 和应用任务。

## 构建参考板

在仓库根目录安装网关依赖。准备 Arm Compiler 6.24、CMSIS Toolbox、Ninja 和锁定的 NXP 器件包。`tools/build.ps1` 优先使用 `AC6_TOOLCHAIN_6_24_0`、`CMSIS_TOOLBOX_BIN`、`NINJA_DIR` 指定的目录。若使用虚拟环境，确保生成 LOG 索引的 Python 能导入 pyelftools。

```powershell
./E18/tools/build.ps1
Get-Content E18/build.log -Tail 12
```

构建使用 `E18.csolution.yml` 的 `e18_freertos_debug` 目标，执行全量重建、Build ID 复核和 LOG 目录生成。检查 `E18/out/E18/e18_freertos_debug/` 内的 `E18.axf` 和 `E18-log-index.json`。构建脚本不烧录。

## 修改位置

- `user/src/main.c` 初始化板卡，调用 `Agent_PortStart()`，再启动业务任务和调度器。不要在业务任务中重复读取 Agent 的 USB 字节流。
- `code/port/rt1064/` 包含收发、采样、锁、USB、Flash 驱动和分区常量。`code/core/` 保持平台无关。
- `tools/update-build-id.ps1` 只扫描核心、当前端口、用户代码和列明的构建配置。生成的 `code/smartcar_build_id.h` 不参与自身哈希。
- 默认演示每 10 ms 更新一组模拟陀螺仪、四元数和姿态角。原 FFT/FIR 演示可在目标编译定义中设置 `E18_DEMO_IMU=0` 后全量构建。两种模式都保留计数器和 LOG 位置，应用触发默认关闭。
- 也可运行 `./E18/tools/build.ps1 -UV4 "D:\Keil_v5\UV4\UV4.exe"`，按实际安装路径修改参数。独立的 µVision 目标输出 `mdk/Objects/rt1064.axf`，默认不启用统计、LOG 或参数 Flash。两种工程使用独立的 Build ID，不能混用索引。IAR 本轮未验证。

详见 [RT1064 附录](../docs/porting/rt1064.txt) 和 [新平台接入步骤](../docs/porting/README.md)。
