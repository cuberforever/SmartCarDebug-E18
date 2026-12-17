# SmartCar MCP 接入、分组与变量授权

自定义芯片请在打开串口的网关进程中设置 [SMARTCAR_PORT_PROFILE](../docs/porting/README.md#串口网关配置)。配置需要匹配设备 Build ID。MCP 继续使用原来的设备会话和变量授权。

> 当前版本只编辑网关共享分组。先用 `smartcar_list_groups` 读取上下文，再创建、更新或删除分组。会话或版本变化时重新读取，禁止用旧本地标签覆盖。AI 临时订阅、人工监听和 RAM 写授权独立管理。


1. 安装本目录的新版扩展并重载 VS Code。连接支持 `mcp_permission` 的 Host，选择设备并绑定固件索引。
2. 在受信任工作区打开侧栏的 **AI / MCP → 配置路径**，选择包含 `gateway/smartcar_debug/mcp_server.py` 的可信项目根目录。插件使用 Host 的 Python 和端口设置。
3. 启用 MCP 后，支持 MCP 的 VS Code 可按需启动服务。使用 Codex 时，点击 **复制 Codex 命令**，核对已有同名配置，然后在 PowerShell 执行并新开会话。从旧版升级时请更新带有 `--write-auth` 的旧启动命令。
4. 打开 **变量监听**，添加变量。在底部面板勾选该行 **MCP** 即允许 MCP 修改该变量，取消勾选即撤销。网页工作台和插件共用网关权限。

权限按设备、固件索引和变量保存。移除监听或停用插件的 MCP 启动器不会撤销权限。需要撤销时，在同一设备和索引下重新添加该变量并取消勾选。旧版限时、限次数授权文件不再用于此流程。

同一份变量勾选授权同时覆盖 RAM 和 Flash。`smartcar_write_parameters` 传 `persist=true`
时会写 RAM、读回确认并保存到车端 Flash；`smartcar_manage_flash` 可查看保存记录和启动
覆盖表，并在授权范围内移除启动覆盖项。`smartcar_set_write_permissions` 可在 MCP 中维护
当前选中设备、当前活动索引下的变量写权限。

## 共享分组

MCP 从配置的项目目录加载工具。更新 Python 代码后重启 MCP 服务或新开会话，确认 `tools/list` 包含 `smartcar_list_groups`。

1. 调用 `smartcar_list_groups`，传入 `device_id` 查看当前方案、所有分组和手动监听。没有活动方案时先在工作台选择或创建方案。
2. 新建用 `smartcar_create_group`，修改用 `smartcar_update_group`，删除整个组用 `smartcar_delete_group`。三者都传设备 ID 和最新查询或编辑返回的 `context`。修改和删除再传 `group_id`。给多个组增删同一批成员时，`smartcar_update_group` 可以传 `group_id: ["g1", "g2"]`，配合 `variables`、`add_log_sites`、`remove_variables` 或 `remove_log_sites`。已入组变量保留各组周期。删除成员要求每组都包含该成员。临时监听独立于组，设备进入新会话后清除。
3. 例如只开启 vision 组日志，修改参数只需在设备 ID、context 和组 ID 之外指定 `log_enabled=true`。下次也要自动开启时再设置 `default_log_enabled=true`。变量对应 `enabled` 和 `default_enabled`。新组四个开关默认关闭。

组成员与默认设置由网关保存，VS Code 和网页共用。关闭开关保留成员。AI 独立采样仍用 `smartcar_subscribe` 和 `smartcar_subscribe_logs`，无需改共享组。分组工具不会授予 RAM 写入权限。详见[网关接口说明](../docs/后端-P2-接口说明.md)。

## 扩展控制工具

- 设备：`smartcar_control_device` 支持串口扫描/连接、断开、重连、切换设备、加入远程香橙派和托管恢复。
- 固件索引：`smartcar_manage_firmware` 支持列出索引、导入本地 ELF/AXF、绑定索引和同步到当前远程香橙派。
- 方案：`smartcar_manage_scheme` 支持新建、加载、复制、重命名、保存快照、删除、导入导出，以及设置波形采样和收藏。
- 录制与历史：`smartcar_control_recording` 支持开始/停止录制和删除已停止会话的分段；`smartcar_archive_history` 将历史增量归档到 PC；`smartcar_export_history` 导出 CSV。
- 保留策略：`smartcar_manage_retention` 支持查看、更新策略参数和立即运行一次保留扫描。
- 标注：`smartcar_manage_annotation` 通过网关执行列表、读取、创建/更新、删除、恢复和修订历史查询；当前设备为远程香橙派时自动代理到香橙派标注库。
- 批量整理：`smartcar_organize_variables` 可按名称、文件或类型条件匹配变量，一次加入一个或多个分组，并在已有标注上合并标签；支持 `dry_run=true` 预览。

这些操作会影响真实设备、配置或本地文件，调用前应先核对 `device_id`、`session_id`、索引 digest 和操作目标。

### MCU 日志输出

从 1.5.10 起，通过源码或面板开启临时 LOG 后，扩展会在后台读取日志。点击「日志输出」查看。同一设备重连后会继续读取，若复位清除了临时监听，请重新勾选调用点。扩展只续约自己的临时监听，AI 的 15 秒订阅仍由 MCP 单独续约。

### 查看旧设备的录制

smartcar_query_history 默认按设备查询。要查看所选网关上的所有录制，在 filters 中同时指定当前 device_id 和 scope 为 library。查看某次录制收到的 LOG 时使用 resource 为 events，并附带录制 session_id。MCAP 只保存样本和相关元数据，归档日志还需导出事件 JSON。扫描恢复、跨设备删除和固件索引删除在工作台「录制与文件」中操作。
