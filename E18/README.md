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
- 参考板构建以 CMSIS 工程为准。仓库中的 IAR 和 µVision 工程没有经过本次构建验证。

详见 [RT1064 附录](../docs/porting/rt1064.txt) 和 [新平台接入步骤](../docs/porting/README.md)。
