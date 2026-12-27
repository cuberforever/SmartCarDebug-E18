# SmartCar MCP 接入、分组与变量授权

**网关 1.3.0 与插件 1.9.0**　串口 MCU 使用匹配的固件索引。同机 Linux 车控由程序自动注册变量，插件显示注册编号。使用 `smartcar_list_devices` 查看 `source_transport`，值为 `local_socket` 时不要绑定 ELF 或同步地址。只读字段不开放授权，同机模式不提供 MCU 参数 Flash。

自定义芯片请在打开串口的网关进程中设置 [SMARTCAR_PORT_PROFILE](../docs/porting/README.md#串口网关配置)。配置需要匹配设备 Build ID。MCP 继续使用原来的设备会话和变量授权。

> 当前版本只编辑网关共享分组。先用 `smartcar_list_groups` 读取上下文，再创建、更新或删除分组。会话或版本变化时重新读取，禁止用旧本地标签覆盖。AI 临时订阅、人工监听和 RAM 写授权独立管理。

**云端标注**只需在电脑 Host 的 TOML 或环境变量中配置。网页和插件使用同一份配置。模型密钥不进入扩展、Edge 或 MCP。插件的 AI 标注默认只补空白，保存不需要 MCP 调参授权。原 `smartcar_suggest_annotation` 与 `smartcar_manage_annotation(action="suggest")` 继续用本地规则生成候选。MCP 没有启动、保存、撤销模型任务的工具。启动 Host 前可通过环境变量设置 `SMARTCAR_AI_BASE_URL`、`SMARTCAR_AI_MODEL` 和 `SMARTCAR_AI_API_KEY`。密钥应保存在本机安全环境中，不要写入项目文件。

**同板双设备**只加入一次 Edge 地址，使用原“切换设备”选择 MCU 或 Linux 程序。`smartcar_control_device` 的 `join_edge` 返回 `connected_devices`，保留原有 `connected_device`。切换后读取当前设备会话、构建和权限，不沿用另一台的标注、授权或组版本。

插件的“触屏控制”只打开网关 `/#drive`。操作员需在车辆所连网关的本机浏览器中解锁，5 秒内再确认一次。MCP、配对密钥和调参授权都不提供解锁或发车能力。若有调参控制权，请先结束调参并释放控制权。发车不是写变量的别名。

## 从源码安装与校验

仓库提供扩展源码。在仓库根目录执行以下命令。本次校验使用 Python 3.14 和 Node.js 24。打包脚本会同时读取网关侧共用的 `watch-plans.js`。

```sh
node --test vscode-extension/test/*.test.js
python vscode-extension/package_vsix.py
python vscode-extension/test/verify-vsix.py
```

在 VS Code 扩展视图的“…”菜单中选择“从 VSIX 安装”，打开 `vscode-extension/elf-address-viewer-1.9.0.vsix`，按提示重载窗口。网关 Python 环境的安装步骤见[仓库首页](../README.md)。

在受信任的工作区打开 MDK 或 CMSIS 工程，首次检测到新产物时默认询问。选择“导入”只处理这次构建，选择“以后自动导入”将当前工程的 `elfAddress.importAfterBuild` 设为 `auto`。可通过“SmartCar: 编译后导入设置…”切换为询问（`ask`）、自动（`auto`）或关闭（`off`）。关闭后仍可运行“SmartCar: 导入最新编译产物”。多目标工程可使用 `elfAddress.buildArtifact` 指定工作区内的 AXF 或 ELF 路径。

自动导入只上传到电脑 Host。同步到车端或绑定匹配的 MCU 需要另行确认，不会更改 MCP 写入权限。编译任务失败或没有退出码时不会自动导入。若使用外部构建工具，请等待产物写完。工程配置了 `GenerateLogIndex` 时还会等待匹配的日志索引。

## 选择 MCU 链路

电脑直接连接时，USB CDC 和 UART 8N1 共用串口列表，实体 UART 需匹配固件的 CRC16 模式和波特率。执行 `smartcar_control_device` 的 `connect` 动作时，用 `transport` 指定 `usb_cdc` 或 `uart`。Linux SPI 通过已配对的 Edge 访问，只能按板端配置恢复。用 `smartcar_list_devices` 查看 `source_transport`、采样预算 `link_budget` 和实际速率 `link_stats`。详见[三种 MCU 链路](../docs/porting/mcu-links.md)。

## 接入 MCP

1. 连接支持 `mcp_permission` 的 Host，选择设备并核对活动索引。
2. 在受信任工作区打开侧栏的 **AI / MCP → 配置路径**。安装总包 wheel 后选择 **使用已安装的网关**，可以直接使用 `Gateway/.venv`。开发版也可选 **指定网关源码目录**，指向包含 `gateway/smartcar_debug/mcp_server.py` 的可信项目根目录。插件复用 Host 的 Python 和端口设置。
3. 启用 MCP 后，支持 MCP 的 VS Code 可按需启动服务。使用 Codex 时，点击 **复制 Codex 命令**，核对已有同名配置，然后在 Windows PowerShell 或 Linux 终端执行并新开会话。从旧版升级时请更新带有 `--write-auth` 的旧启动命令。
4. 打开 **变量监听**，添加变量。在底部面板勾选该行的 **MCP 授权**，允许 MCP 修改该变量。勾选不会立即写入，取消勾选即撤销。网页工作台和插件共用网关权限。

权限按设备、固件索引和变量保存。移除监听或停用插件的 MCP 启动器不会撤销权限。需要撤销时，在同一设备和索引下重新添加该变量并取消勾选。旧版限时、限次数授权文件不再用于此流程。

对于支持参数 Flash 的 MCU，同一份变量授权同时覆盖 RAM 和 Flash。同机 Linux 车控仅支持 RAM。`smartcar_write_parameters` 传 `persist=true`
时会写 RAM、读回确认并保存到车端 Flash。`smartcar_manage_flash` 可查看保存记录和启动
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
- 固件索引使用 `smartcar_manage_firmware`。未连接设备时，可用 `import_elf` 导入电脑上的 ELF 或 AXF，或用 `list` 查看已有索引。接入后先核对设备和会话。`sync_edge` 仅向当前选中且在线的远程 MCU 同步解析结果。构建标识匹配后可用 `bind` 绑定。离线时返回 `DEVICE_OFFLINE`，请求期间切换目标或断开时需刷新状态并重新确认。编译通知不会授予 MCP 额外权限。
- 方案：`smartcar_manage_scheme` 支持新建、加载、复制、重命名、保存快照、删除、导入导出，以及设置波形采样和收藏。
- 录制与历史：`smartcar_control_recording` 支持开始/停止录制和删除已停止会话的分段；`smartcar_archive_history` 将历史增量归档到 PC；`smartcar_export_history` 导出 CSV。
- 保留策略：`smartcar_manage_retention` 支持查看、更新策略参数和立即运行一次保留扫描。
- 标注：`smartcar_manage_annotation` 通过网关执行列表、读取、创建/更新、删除、恢复和修订历史查询；当前设备为远程香橙派时自动代理到香橙派标注库。
- 批量整理：`smartcar_organize_variables` 可按名称、文件或类型条件匹配变量，一次加入一个或多个分组，并在已有标注上合并标签；支持 `dry_run=true` 预览。

这些操作会影响真实设备、配置或本地文件，调用前应先核对 `device_id`、`session_id`、索引 digest 和操作目标。

### MCU 日志输出

通过源码或面板开启临时 LOG 后，扩展会在后台读取日志。点击「日志输出」查看。同一设备重连后会继续读取，若复位清除了临时监听，请重新勾选调用点。扩展只续约自己的临时监听，AI 的 15 秒订阅仍由 MCP 单独续约。

### 查看旧设备的录制

smartcar_query_history 默认按设备查询。要查看所选网关上的所有录制，在 filters 中同时指定当前 device_id 和 scope 为 library。查看某次录制收到的 LOG 时使用 resource 为 events，并附带录制 session_id。MCAP 只保存样本和相关元数据，归档日志还需导出事件 JSON。扫描恢复、跨设备删除和固件索引删除在工作台「录制与文件」中操作。
