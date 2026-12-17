# MCP 写参数操作指南（smartcar_write_parameters）

## 当前版本的操作步骤

1. 更新并重启网关和 MCP 服务。使用远程车端时同步更新 Edge。旧启动配置请移除 `--write-auth` 和 `--max-old-value-age-ms`。
2. 在工作台选中目标设备，把可写变量加入「当前监听」。在变量旁勾选「允许 MCP 修改」，立即保存，无需点击「写入」。同一授权同时覆盖 RAM 和 Flash 写入。
3. 调用 `smartcar_write_authorization_status` 查看当前设备、活动索引和已允许的变量 key。调用 `smartcar_write_parameters` 只需提供 `device_id` 和 `items`，每项包含 `key` 与 `value`。
4. 取消勾选即可撤销。已经发出的写入不会回滚。移出监听只改变采样，若要撤权请先取消勾选。

权限默认关闭，按设备、固件索引和变量 key 保存，重连及重启后仍生效。所有连接到该工作台的 MCP 客户端共享勾选结果。`smartcar_write_parameters` 可传 `persist=true` 将同一已授权变量写入并保存到车端 Flash；`smartcar_manage_flash` 可查看保存记录/启动覆盖表并移除授权范围内的启动覆盖项。`smartcar_set_write_permissions` 可在 MCP 中维护同一授权集合。网关连接凭据和车端控制权互斥仍有效。

无需授权文件、配额或采样订阅。`--audit-log` 可选，仅记录写入结果。旧授权文件不再生效，旧工具不能授予或撤销权限。
