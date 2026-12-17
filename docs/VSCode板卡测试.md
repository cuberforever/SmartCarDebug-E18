# 从 VS Code 验证 E18

本机 Host 默认使用 `127.0.0.1:8765`。在 VS Code 的命令面板搜索 `SmartCar` 或 `网关`。已打开的窗口可以运行 `Developer: Reload Window` 来加载刚安装的扩展。

> **v1.0.0 正式版（2026-12-16）**：先安装
> `dist/release-v1.0.0/elf-address-viewer-1.0.0.vsix`（`code --install-extension ... --force`，安装升级细节见
> [变量标注 v1.0 安装升级指南](变量标注v1.0安装升级指南.md)），并让网关为 `1.0.0`
> （`health.capabilities` 含 `annotations`）。旧版 0.5.2 插件与旧网关没有变量标注编辑入口。

## 变量标注（v1.0）

1. 先连接网关与设备/索引；在 C/C++ 源码中打开包含变量的文件。变量声明上方会出现地址、监看与标注入口：
   已标注变量显示中文摘要（如 `左轮速度 · cm/s`）和「编辑标注」；未标注变量显示「＋ 标注」。
   同一行多个变量保持原有的地址/监看折叠提示。
   > 发布后源码交互复核（2026-12-16 17:5x，尚未重建 VSIX、未在真实宿主复测新增剪贴板）：已标注行合并重复的标注 CodeLens——保留可点击的中文名/单位摘要（点击即编辑），仅未标注变量显示「＋ 标注」；QuickPick 搜索补充标注描述/枚举；409 冲突增加“复制本地内容”（只复制表单 JSON，不写网关）；元信息显示更新时间。详见 交互复核记录 与 [前端接入文档](变量标注前端接入.md)；安装发布包 1.0.0 VSIX 时仍以发布时行为为准。
2. 打开标注编辑页的任一入口：
   - 源码 CodeLens 的摘要或「编辑标注」/「＋ 标注」；
   - 编辑器右键 **SmartCar: 编辑变量标注**（解析当前光标变量）；
   - 命令面板 **SmartCar: 查看或编辑变量标注**（或由侧栏/源码传入目标）；
   - 侧栏变量/Watch 行末尾的「编辑标注」/「＋ 标注」按钮。

   每个 `(build_id, index_digest, var_key)` 在独立 WebviewPanel（标注页）中打开；同一变量再次打开会聚焦已有面板。
   关闭面板后，未保存草稿在当前扩展宿主会话内可再次打开恢复；重启 VS Code 后草稿不保留，已保存内容仍在网关。
3. 编辑中文显示名（`display_name`）、描述、物理单位（`unit`）、参考范围、标签和枚举含义；保存与浏览器使用同一
   `/api/v1/annotations` 契约和 `expected_revision` 乐观锁。**物理单位只来自标注的 `unit`**，不会把索引中的编译单元路径当单位。
4. 侧栏 Watch/变量行显示中文名、原始符号、实时值、物理单位、标签与枚举含义；变量搜索支持原始名、中文名、标签和源码文件。
   源码区 Hover 显示缓存中的中文名、说明、单位、参考范围、标签、枚举含义，以及已有采样值（不新增采样订阅、不发标注 HTTP）。
5. 修订历史可展开并恢复旧版本（写成新修订）；删除后历史保留，可从较早修订恢复。保存/删除/恢复遇到 409 时按页面提示处理：
   `revision_mismatch` 保留本地草稿并提示重新加载/以最新版本为基准再保存；`provenance_protected` 只在用户弹窗确认后发送 `force:true`，不自动重试/不自动 force。
6. 与浏览器同时连接同一网关时共享 SQLite 中的标注；两端并发修改由乐观锁保护。切换固件/索引后旧编辑页的目标校验会拒绝写入，旧构建的标注不会显示到新构建。
7. 旧网关（无 `annotations` capability）下不显示标注 CodeLens/Hover/入口或给出友好错误/提示，原有地址、监看、LOG、方案、波形功能照常可用。
8. **真实宿主验证边界**：本轮发布在独立 VS Code profile 中的安装/激活/交互结果见
   变量标注 v1.0 发布说明 的验证章节；真机连接与烧录仍需按本文下面的接车步骤和 `docs/porting/rt1064.txt` 现场核验，不能把模拟/demo 结果当作真机验收。**发布后（18:38 烧录后）**：OrangePi 已安装 v1.0.0 + orphan-recovery hotfix，`annotations` 真机 HTTP 已验证；旧 build `a7f996…` 时代完成 10 分钟长录（605.193 s/12102 samples/0 drop/0 gap/11 完整段）与 RAM+Flash 写 123456、写回 10 并保存成功，但旧 build 的 Flash 冷启动恢复未证明（USB 层复位未复位 MCU）；**f475 已于 18:38 受控烧录并运行、Edge 已绑定 `43d6…`**（旧 `a7f996…` 参数被跳过，`test_instance.y` 默认 2）；`f475-postflash` 报告（`_local/audit/f475-postflash-validation.md`，19:14 定稿）记录两次 nRESET 硬件复位后 Flash 恢复 123456 / 默认 2、LOG 16 条、5 s/90 s 新 build 录制 0 drop/0 gap 通过；**报告未覆盖的 10 分钟长录、断电/看门狗、Host 远端等仍待验证，最终验收以 lead 汇总为准**。`E18/tmp` 仍为 f07f 重建状态（当前 `E18/out` 是 canonical c13d），不要无 `-r` 增量构建；`dist/release-v1.0.0/` 是发布时快照、不含 hotfix（见发布说明 §4.1/§5.6）。VS Code 发布后源码的剪贴板等交互优化未在真实宿主复测，也未重建 VSIX。

## 网关配置与状态

- 若 Host 需要指定配置文件（例如带私有 CA 的 `remote_ca` 或独立 `data_dir`），先关闭当前 8765 端口上的 Host，创建 `_local/host.toml`，在设置中把 `elfAddress.gatewayConfig` 指向它（绝对路径，或相对当前 VS Code 工作区的路径），再运行“网关串口”。插件只在没有可复用 Host 时才带 `--config` 启动；它不会结束或接管其他端口上的服务。
- 同端口已有另一个 Host（配置路径不一致）时，插件会提示冲突，不会把新配置当作已生效。修改 `gatewayConfig` 或配置文件后需要明确重启 Host。
- 状态栏悬停会显示当前 Host 的实例 ID、版本、HTTP/HTTPS 和远端 CA 是否加载；不显示配对密钥。
- 配置预检可单独执行，不启动服务：

```powershell
python -m smartcar_debug --check-config --config _local\host.toml
```

  它检查端口/监听地址、数据目录、TLS/CA、配对哈希、串口路径和工具链无关的运行条件，输出 JSON；有错误时退出码为 1。Edge 的托管串口失败会展示状态、上次错误和下次重试；可通过已配对请求调用 `POST /api/v1/managed/recover` 让 Edge 使用已配置串口重连。

## 接车与调参

1. 将 E18 USB CDC 接到电脑，点击右下角 **网关串口**，选 **扫描并连接本地串口**，再选择对应的 COM 口。在 **网关 Watch** 中确认设备在线、协议 `v2`，以及固件索引状态。
2. 用 **SmartCar: 导入固件到网关** 导入当前板上固件对应的 `E18.axf`。索引已经导入时使用 **SmartCar: 绑定已导入的固件索引**。构建标识应与板上固件匹配。
3. 用 **SmartCar: 添加网关 Watch** 按文件、名称选择变量，或在源码中用 **添加光标变量到网关 Watch**。临时监看可直接开始。持久监看先用 **网关: 管理监看方案** 新建或切换方案，再选择保存目标。选中 Watch 行可独立修改采样周期。
4. 在 Watch 里选 `test` 进行写值验证，等首个有效采样后将其写为 `7`，确认出现读回结果。若固件启用了参数 Flash，再勾选 **保存到车端 Flash** 写入 `8`，等到 Flash 保存确认后断电重连。仍运行同一构建时，`test` 应在上电后恢复为 `8`。固件中的 `a` 会持续递增，适合观察曲线。

E18 统一使用 `e18_freertos_debug` 构建目标。在 `E18/E18.csolution.yml` 把 `AGENT_ENABLE_LOG` 设为 `1` 开启日志，设为 `0` 关闭。改宏后用同一目标重新编译和烧录。CMSIS Build 成功后会通过 `GenerateLogIndex` 自动更新 `E18-log-index.json`，仍需在“网关: 导入日志目录”中导入。固件、AXF 和日志目录须对应同一次构建。 E18 AXF · 匹配的日志目录

## 日志和远程车端

- 用 **网关: 导入日志目录** 和 **网关: 选择日志调用点**。先选临时或持久，持久订阅需要选择一个已有方案。**网关: 筛选 MCU 日志** 支持按源码路径或日志内容过滤，留空恢复显示全部。
- 连接香橙派时，用 **SmartCar: 加入远程车端** 输入 HTTPS 地址、Edge ID、别名和配对密钥。Host 继续复用现有的 Edge 配对和索引同步接口。

## VOFA+

| 要看什么 | VOFA+ 本机 UDP 接收 | VS Code 命令 |
|---|---|---|
| 实时波形 | `9871`，JustFloat | **SmartCar: 启动或停止 VOFA+ 波形转发** |
| 文本日志 | `9872`，RawData | **网关: 启动或停止 VOFA+ 日志转发** |

波形选择已有 Watch 或波形采样项。通道 0 是设备时间（秒），后续顺序以 VS Code 启动反馈为准。不同采样周期的通道在两次新样本之间沿用最近值。日志行用同一设备时间显示到微秒，继承 VS Code 的当前日志筛选。两条 UDP 流可分别在 VOFA+ 中配置。 [VOFA+ JustFloat](https://www.vofa.plus/docs/learning/dataengines/justfloat/) · [VOFA+ RawData](https://vofa.plus/docs/learning/dataengines/rawdata/)
