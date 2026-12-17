# 香橙派 Edge 部署与远程连接验证清单

更新日期：2026-12-16。目标是把当前 E18 固件通过 USB CDC 接到香橙派 4，
启动 Edge，再从 PC Host 以路径 C 加入并验证；路径 B（浏览器直接访问车端）
也一并覆盖。本文按**当前代码实现**整理，并标出尚未实施的后续项。硬件到位后
先做本文的只读连通性检查；本文不代替真机验收。

依据：部署审计与下一阶段计划 §2、§4、§6，
HANDOFF 和 [RT1064 移植说明](rt1064.txt)。文档与实物不一致时，
先核对本次构建产物和本次握手，再继续。

> **v1.0.0 发布（2026-12-16）**：网关/Edge 已从 0.4.3 升至 `1.0.0`，部署包名为
> `smartcar-edge-1.0.0.tar.gz`；wheel 仍包含全部模块和 **7 个 web 静态资源**
> （含 `annotations.js`、`annotations.css`）。升级时只解包到新的 release 目录并替换
> venv 中的 wheel，保留 `/etc/smartcar-debug` 配置与 `/var/lib/smartcar-debug` 数据目录；
> 标注表在首次启动时自动创建，不需要手工迁移。具体步骤、回滚与验收见
> [变量标注 v1.0 安装升级指南](../变量标注v1.0安装升级指南.md) 与
> 变量标注 v1.0 发布说明。

> **发布后真机增量（2026-12-16 18:38 烧录后；新 build 验证见 `f475-postflash` 报告，最终验收以 lead 汇总为准）**：
> OrangePi 已安装 v1.0.0 并部署 orphan-recovery hotfix；真机 `health` 返回 `version=1.0.0`、
> `capabilities` 15 项（含 `annotations`），`annotations` 真机 HTTP 已验证。**f475 已于 18:38 受控烧录并运行，旧 `a7f996…` 时代结束**：
> 板端运行 build `f475187b…`，`car-01` 自动重连 online，已导入并绑定索引 `43d6cb3f…`、导入日志目录
> （1 个 eligible 点 `user/src/main.c:50`）；仅按 cbuild-run 写 `0x70000000..0x70016800`、未整片擦除，
> 旧整片/参数备份在 `_local/firmware-f475/`，旧 `a7f996…` 参数记录被跳过（`test_instance.y` 回到默认 2）。
> **旧 build `a7f996…` 时代真实测试**：10 分钟长录 605.193 s / 12102 samples / 0 drop / 0 gap / 11 完整段；
> RAM+Flash 写 123456、写回 10 并保存成功；3 种 USB 层复位均未复位 MCU，旧 build 的 Flash 冷启动恢复未证明。
> **新 build 的冷复位恢复、LOG、短录/写入等见 `f475-postflash` 报告（`_local/audit/f475-postflash-validation.md`，19:14 定稿）：两次 nRESET 硬件复位后 Flash 恢复 123456 / 默认 2、LOG 16 条、5 s/90 s 新 build 录制 0 drop/0 gap 均记录通过；最终验收以 lead 汇总为准。**
> `E18/tmp` 的 188 个 `.o` 仍为 18:23 f07f 重建状态（`E18/out` 已是 canonical c13d），不要无 `-r`
> 增量构建。部署包口径：`dist/release-v1.0.0/` 是发布时（16:19）快照、不含 orphan-recovery hotfix；
> hotfix 后重建的 Edge 包为 `dist/edge/smartcar-edge-1.0.0.tar.gz`（SHA-256 `2994f497…`，wheel `3dfe46b7…`，17:31；
> 内嵌文档早于本次更新），**hotfix 包与最新文档以仓库为准**；重装前与 lead 核对最终包。
> 详见 发布说明 §4.1/§5.6 与 `_local/audit/firmware-f475-flash-result.md`。

## 0. 当前基线、边界与后续项

### 0.1 必须遵守的边界

- 仅在受控局域网部署。**当前未配对客户端仍可读取完整变量索引、变量名和地址**，
  设备列表、工作区、日志也只读返回；配对主要限制远端修改，不是完整的读权限隔离。
  首测不要放到公共网络。
- 当前 E18 只有一个构建目标 `e18_freertos_debug`。`E18/code/core/agent.h` 中的
  `AGENT_ENABLE_LOG (0)`、`AGENT_ENABLE_PARAM_FLASH (0)` 等只是没有外部定义时的
  兜底默认值；实际开关看 `E18/E18.csolution.yml` 与 `E18/E18.cproject.yml`。
  当前工程定义开启统计、LOG、ISR 数字日志和参数 Flash（`SMARTCAR_ENABLE_FLASH=1`），
  图像默认关闭。**板上实际编译进去的能力以握手和接口为准**，不要凭示例值判断。
- 当前 AXF：`E18/out/E18/e18_freertos_debug/E18.axf`；配套日志目录：
  `E18/out/E18/e18_freertos_debug/E18-log-index.json`；固件标识头：
  `E18/code/smartcar_build_id.h`。用 [RT1064 移植说明](rt1064.txt) 中带
  `--target all` 的构建命令生成；链接后的 `GenerateLogIndex` 会重建配套 JSON。
- 不再写死某个 `build_id` 或 AXF SHA-256。每次以第 5 节的命令读取**本次** AXF
  字节哈希、本次日志 JSON 的 `build_id`/`artifact_sha256` 和本次 `/api/v1/devices`
  握手值。日志点数、Flash、最小周期、槽位同样以本次握手/接口为准。
- **构建 ID 已改为构建前输入指纹自动生成**（2026-12-15 实现并本地验证）。正式工程
  不再按 LOG/ISR 开关位手改 `smartcar_build_id.h`：`E18/tools/update-build-id.ps1`
  在构建前按 29 个受管输入（`E18/code`、`E18/user` 源文件与 5 个构建配置/链接脚本）
  生成 16 字节 `build_id`，链接后由 `GenerateLogIndex` 校验；详见
  [rt1064.txt](rt1064.txt)“构建 ID 自动生成”。覆盖有限（`libraries/`、`freertos/`、
  `cmsis_dsp/` 与工具链/环境不在输入内）；`build_id` 相同仍可能对应不同 AXF/索引。
- **烧录前门禁（不在本部署流程内）**：只对 `build_id`、日志目录匹配或“编译成功”
  不足以证明产物可用于烧录。增量恢复旧源码且 mtime 倒退时，曾复现 `build_id` 仍为
  `f475187b…`、但 AXF 为 `1477f1f9…`、变量索引 digest 为 `085559d4…`、7117 变量
  （含 `build_id_layout_probe`）的混合 AXF，且 `-Verify`、`GenerateLogIndex` 都通过。
  确需烧录时，必须先在干净源码上用 `E18/tools/build.ps1`（`--target all -r`）或删除
  `E18/tmp` 全量重建，确认构建日志 `[1/189]`…`[189/189]`、`Build ID verified`、
  `Log catalog updated`，并复核 AXF SHA-256、变量索引 digest、变量数、
  `test_instance.x` 与无临时 probe；不要用 IDE/手工增量构建的 AXF 烧录。若重建后
  哈希与当前不一致，先查差异，不要直接改成“应该没事”。
- 若重编后 `build_id` 相同而索引/AXF 不同，网关会以“同一固件标识已对应另一份索引”
  拒绝；不要清库绕过，暂停导入/绑定并报告。旧固件、Flash 映射、持久监看身份不明时
  也不要恢复。
- **当前状态（2026-12-16 18:38 受控烧录后；本部署流程不烧录）**：f475 已烧录并运行：
  `f475187b…` / AXF `c13d19ff…` / 索引 digest `43d6cb3f…`（6861 变量）；RAM 读回 build `f475…`、
  代码段读回 `292eb7d3…5f99` = canonical PT_LOAD；仅写 `0x70000000..0x70016800`、未整片擦除。
  OrangePi Edge `car-01` 已自动重连 online，`active_index` 已绑定 `43d6…`（`parses=1`），日志目录
  `sites=1`（`user/src/main.c:50`）；旧索引 `a046…`（`a7f996…/c99e…`）保留未绑定，旧方案未清但不参与；
  旧 Flash 参数被跳过（`test_instance.y` 实测 2，`a` 未恢复 32）；烧录读回（18:39）时参数扇区物理未变，
  但 `f475-postflash` 19:06–19:07 的 PERSIST 写入已覆盖旧参数扇区（旧固件回退需同时恢复
  `old-params-0x703FF000.bin` 或整片备份）。**旧 `a7f996…/a046…` 时代结束**：
  不要再把 `a046…` 绑到 f475 设备、不要用新 AXF 解释旧地址。**备份/回退**：
  `_local/firmware-f475/old-flash-0x70000000-4MiB.bin`（`a45ca2f9…6190`）、
  `old-params-0x703FF000.bin`（`df4ba060…80bd`）；回退步骤见烧录报告 §8（未执行/未验证），
  不要用 f07f 回退、不要清库/不要 `erase --chip`。**f07f 警告**：18:23 重建的 f07f（AXF `f07f0383…`、
  日志 `1acc2cc3…`、map `f2e6bc27…`；同 build ID/同 PT_LOAD、仅 `.comment` 不同）已留档、未烧录；
  当前 `E18/out` 是 canonical c13d，但 `E18/tmp` 的 188 个 `.o` 仍是 18:23 f07f 重建状态——
  不要无 `-r` 增量构建，需重建用 `build.ps1`（`--target all -r`）或删 `E18/tmp` 全量重建并复核四元组。
  本文不写死验收期望值，仍以第 5 节的三来源实际核对与现场握手为准。
- **发布后真机增量（2026-12-16 18:38 后；新 build 验证见 `f475-postflash` 报告，最终验收以 lead 汇总为准）**：
  OrangePi 已安装 v1.0.0 + orphan-recovery hotfix，真机 `health` 为 15 项 capabilities（含 `annotations`），
  `annotations` 真机 HTTP 已验证；abrupt Edge reboot 后遗留的 orphan 会话已由 hotfix 标记 `incomplete`
  （`reconcile_orphaned_sessions`，见发布说明 §4.1）。**旧 build `a7f996…` 时代真实测试**：10 分钟长录
  605.193 s / 12102 samples / 0 drop / 0 gap / 11 完整段（MCAP 835,481 B，session `1573b349…` completed）；
  RAM 写 `test_instance.y=123456` 成功、随后写回 10 并 PERSIST 保存成功（`flash=saved`，Flash 账本
  verified_this_boot）。**旧 build 的 Flash 冷启动恢复未证明**：3 种 USB 层复位只使 USB 重新枚举/Edge
  新 session，MCU `boot_id=000087b2da5b9aad` 未变。**新 build** 除烧录成功/运行 build/读回/Edge online/
  绑定 `43d6…`/日志目录导入（`sites=1`）外，`f475-postflash` 报告（`_local/audit/f475-postflash-validation.md`，
  19:14 定稿）记录：两次 nRESET 硬件复位后 Flash 恢复 123456 / 默认 2、LOG 16 条、5 s/90 s 新 build
  录制 0 drop/0 gap 均通过；**报告未覆盖的 10 分钟长录、断电/看门狗、Host 远端等仍待验证，最终验收以 lead 汇总为准**。
  上述真机写入/长录属于旧 build 阶段，不等于新固件已验收。
- 路径 C 的能力统一透传（`transport`、`capabilities`、`index_state`、
  `last_sample_age_ms` 等建议字段）、VS Code/Web 菜单预置灰、设备快照状态展示
  **尚未完成**。本阶段以 Edge 的 `/api/v1/logs` 返回的 `supported`、`sites` 和
  `/api/v1/devices` 实际字段为准。远端 LOG 代理代码已存在，真机转发仍待验证。
- 不改逐飞驱动，不烧录固件。当前板子应已运行所需固件；本流程只是换 USB CDC
  接线和部署服务。若确实需要重烧，先按交接文档核对授权、原镜像和恢复方法。
  当前板上已运行 f475（见上）；本文不包含烧录步骤，确需重烧时另须遵守上面的 `-r` 全量
  重建与产物复核门禁、授权与备份/回退要求。
  用户只有一根线，调试器和 USB CDC 需要换插。
- 不删除、不覆盖已有用户文件：不清理 `/opt/smartcar-debug/app`、`/etc/smartcar-debug`、
  `/var/lib/smartcar-debug` 中已有内容；安装包解开到新建的 release 目录；已有配置、
  systemd 单元、数据目录先备份再修改。

### 0.2 当前实现与后续项（不要在验收中混为一谈）

| 事项 | 当前实现（本文按此操作） | 尚未实施的后续项 |
| --- | --- | --- |
| 日志页凭据 | 日志页有独立的“车端配对密钥”输入框；和主工作台不共享 token，直接访问 Edge 时需再填一次本客户端 token | 统一同源会话；切车时清空旧凭据 |
| Host 启动 | `python -m smartcar_debug` 发现同端口兼容 Host 会复用旧进程；插件自动拉起未必带 `--config` | 插件可配置网关路径；状态页显示实例、版本、CA 是否加载 |
| 固件身份 | `build_id` 由构建前 29 个受管输入的指纹自动生成（覆盖有限）；网关在绑定索引/导入日志目录时校验 `build_id`、`artifact_sha256` 并拒绝不匹配；无集中三来源面板 | 错配界面同时显示三个来源并禁用操作；烧录前全量重建/构建日志门禁未自动断言 |
| 能力发布 | 快照中有 `param_flash`、`image` 等字段；LOG 看 `/api/v1/logs` 的 `supported`、`sites` | 统一能力字段、前端置灰、`last_sample_age_ms` 等 |
| 匿名读取 | 索引、设备、工作区、日志可匿名 GET；首测限受控调试网 | 详细索引和敏感录制按团队策略限制为已配对 |
| 自动清理 | `retention_service.py` 在网关 lifespan 启动/停止，默认启用；整会话删除最旧 `completed` 会话（含最后段）；只读 `GET /api/v1/retention` 看状态；审计 `data_dir/retention-audit.jsonl` | 前端展示、手动 CLI/dry-run、归档确认落库（`archive_required=true` 目前无生产归档状态源，不会删）、incomplete/corrupt/missing 会话的后续处理；详见 §3.7 与 [保留与归档策略设计](../保留与归档策略设计.md) §10 |
| 日志目录随 C 同步 | 索引可经 Host 解析后同步到 Edge；日志目录仍需在 Edge 或 VS Code 单独导入 | 配套日志目录随索引确认后自动同步 |

## 1. 先填一张变量表

后面命令中的占位符统一替换为下表值。建议先把这些值记在本地，不要提交到仓库或
截图外传。

| 变量 | 示例 | 说明 |
| --- | --- | --- |
| `<PY>` | `C:\Users\cuberforever\AppData\Local\Programs\Python\Python314\python.exe` | PC 上可用的 Python 3.11+；本机 `python` 不在 PATH 时填绝对路径 |
| `<EDGE_IP>` | `192.168.1.50` | 香橙派实际局域网 IPv4，最好在路由器做 DHCP 保留 |
| `<PC_IP>` | `192.168.1.20` | PC 局域网 IPv4，供 Edge 回发 UDP 样本 |
| `<EDGE_ID>` | `car-01` | 车端稳定身份，写进 Edge 配置，之后保持不变 |
| `<EDGE_PORT>` | `8765` | Edge HTTPS 端口；PC Host 也常用 8765，但两者在不同机器上 |
| `<EDGE_NAME>` | `一号车` | 页面显示名 |
| `<TOKEN>` | 随机字符串 | 某个客户端的原始配对密钥；每个客户端单独生成 |
| `<TOKEN_HASH>` | 64 位小写十六进制 | 该 `<TOKEN>` 的 SHA-256，写进 Edge `[pairing]` |
| `<CA_CRT>` | `D:\work\SmartCarDebug-E18\_local\certs\ca.crt` | PC 上的 CA **公钥**证书，Host 的 `remote_ca` 指向它 |
| `<CA_WORK>` | `C:\Users\cuberforever\smartcar-ca`（仓库外目录） | 仅在受控 PC 上保存 CA 私钥的工作目录；不要放进仓库 |
| `<AXF>` | `E18\out\E18\e18_freertos_debug\E18.axf` | 本次构建的 AXF |
| `<LOG_JSON>` | `E18\out\E18\e18_freertos_debug\E18-log-index.json` | 同次构建配套的日志目录 JSON |
| `<USB_BY_ID>` | `/dev/serial/by-id/usb-...` | 香橙派上 E18 USB CDC 的稳定路径 |
| `<VER>` | `1.0.0` | 打包脚本从 `pyproject.toml` 读出的版本号 |
| `<REL>` | `/opt/smartcar-debug/releases/smartcar-edge-<VER>-<时间戳>` | 本次解包出来的新 release 目录，不复用旧目录 |

## 2. PC 侧准备

### 2.1 确认端口和已有 Host，不要误杀别的服务

`python -m smartcar_debug` 发现同端口已有兼容 Host 时，会直接复用它并以 0 退出，
**不会因为新命令带了 `--config` 就应用新配置**。因此要先确认 8765 上现有进程是否
自己启动的 Host、是否需要用新配置：

```powershell
Get-NetTCPConnection -LocalPort 8765 -State Listen -ErrorAction SilentlyContinue |
  Select-Object LocalAddress, LocalPort, OwningProcess
# 将上一步的 PID 代入；先看清命令行再决定，不要结束无关服务
Get-CimInstance Win32_Process -Filter "ProcessId=<PID>" |
  Select-Object ProcessId, CommandLine
```

- 若确认是自己要替换的旧 Host：关闭对应终端，或按 PID 结束该进程后再启动新 Host。
- 若不想动现有 Host：远程验证改用另一个端口（例如 `port = 8876`）和独立
  `data_dir`，避免影响当前本机会话。
- 启动新 Host 后核对 `/api/v1/health.instance_id` 和监听 PID；**若 `instance_id`
  仍是旧的，说明新启动被复用，配置没有生效**。`__main__.py` 复用时只比对
  `service/api_version/mode/mcu_handshake`，不比对 `remote_ca`、端口或数据目录。
- 先显式启动带配置的 Host，再打开插件。插件自动拉起的 Host 未必带自定义配置；
  插件配置路径和状态页展示属于后续项（见 §0.2）。

### 2.2 生成配对密钥和 SHA-256

为**每个客户端**单独生成一个 token：Host（路径 C）一个，手机/浏览器（路径 B）
各自一个；日志页复用其所属客户端的 token。原始 `<TOKEN>` 只交给该客户端，
Edge 配置只保存 `<TOKEN_HASH>`。

```powershell
$Py = '<PY>'
& $Py -c "import secrets, hashlib; t = secrets.token_urlsafe(32); print('TOKEN=' + t); print('SHA256=' + hashlib.sha256(t.encode()).hexdigest())"
```

输出两行：第一行是本次客户端的 `<TOKEN>`，第二行是写进 Edge `[pairing]` 的
`<TOKEN_HASH>`。不要把原始 token 放进 `edge.toml`、工单或截图。

### 2.3 证书流程（固定一条流程）

角色固定如下：

| 对象 | 生成/保管位置 | 用途 |
| --- | --- | --- |
| CA 私钥 `ca.key` | **只在受控 PC** 的 `<CA_WORK>`，仓库外并单独备份 | 签发服务器证书；绝不发给车端、绝不进仓库/部署包 |
| CA 公钥证书 `ca.crt` | PC、手机/浏览器信任库；Host `remote_ca` | 客户端只信任它；可以公开发布 |
| Edge 服务私钥 `car-01.key` | **只在车端** `~/smartcar-certs`，最终装到 `/etc/smartcar-debug/` | 服务 HTTPS 私钥；不发给 PC、不进仓库/部署包 |
| Edge CSR `car-01.csr` | 车端生成后交给 PC 签发 | 只含公钥和主体名，不含私钥 |
| Edge 服务器证书 `car-01.crt` | PC 用 CA 签发，返还车端 | `tls_cert`；SAN 必须包含实际访问 IP/DNS |

**第一步：车端生成服务私钥和 CSR。**

```bash
umask 077
install -d -m 0700 ~/smartcar-certs
cd ~/smartcar-certs
openssl genpkey -algorithm RSA -pkeyopt rsa_keygen_bits:2048 -out car-01.key
openssl req -new -key car-01.key -subj "/CN=car-01" -out car-01.csr
```

**第二步：在受控 PC 上准备 CA。** 目录放在仓库外（下方为 Git Bash/WSL 示例）；
已有 CA 时跳过生成两条，继续用原 `ca.key`/`ca.crt`，不要覆盖。

```bash
umask 077
mkdir -p ~/smartcar-ca
cd ~/smartcar-ca
# 仅首次创建 CA 时执行：
openssl genpkey -algorithm RSA -pkeyopt rsa_keygen_bits:3072 -out ca.key
openssl req -x509 -new -key ca.key -sha256 -days 3650 \
  -subj "/CN=SmartCar Debug CA" -out ca.crt
```

`ca.key` 只能留在这台受控 PC 上；按组织要求备份并限制文件权限。不要把
`ca.key` 复制到香橙派、仓库或发送给他人。

**第三步：PC 取回 CSR，签发含实际访问地址的服务器证书。**

```bash
scp orangepi@<EDGE_IP>:~/smartcar-certs/car-01.csr .
```

用实际访问地址填写 SAN。若用 IP 访问就写 `IP:<EDGE_IP>`；若同时用 DNS 名访问，
把真实且可解析的 DNS 名一并写入；不要写与访问地址无关的名字。下列示例
`192.168.1.50`、`car-01.local` 必须替换：

```bash
cat > car-01.ext <<'EOF'
subjectAltName=IP:192.168.1.50,DNS:car-01.local
extendedKeyUsage=serverAuth
EOF
openssl x509 -req -in car-01.csr -CA ca.crt -CAkey ca.key -CAcreateserial \
  -out car-01.crt -days 825 -sha256 -extfile car-01.ext
openssl verify -CAfile ca.crt -verify_ip 192.168.1.50 car-01.crt
openssl x509 -in car-01.crt -noout -subject -dates -ext subjectAltName
```

**第四步：只把服务器证书返还车端。** 之后在 §3.4 安装到
`/etc/smartcar-debug/`。CA 证书不需要、也不应放到车端服务器配置里。

```bash
scp car-01.crt orangepi@<EDGE_IP>:~/smartcar-certs/
```

**第五步：客户端只信任 CA 公钥证书。**

- PC Host：把 `ca.crt` 复制到仓库忽略目录，例如
  `D:\work\SmartCarDebug-E18\_local\certs\ca.crt`，Host 的 `remote_ca` 指向它。
  `_local/` 已被 `.gitignore` 排除；`deploy/linux/` 下的 `.example` 不含任何本机
  配置、私钥或数据库。
- 手机/浏览器（路径 B）：把 `ca.crt` 安装为受信任的根证书后，再访问
  `https://<EDGE_IP>:<EDGE_PORT>/`；不要为了省事长期点过证书警告。
- 只分发 `ca.crt`。`ca.key`、`car-01.key` 均不出各自的受控位置。
- 更换 `<EDGE_IP>` 或 DNS 名时，更新 SAN、`listen` 和连接地址，重签服务器证书；
  尽量保持 `edge_id` 不变。客户端继续信任同一 CA；若更换 CA，所有客户端都要
  重新安装新的 `ca.crt`，否则 Host 校验失败。

### 2.4 Host 配置

使用仓库已忽略的 `_local/host.toml`，或仓库外路径；**不要再用
`deploy/linux/host.toml.local`**——该文件不在现有忽略规则内，可能被误打包或误提交。
`deploy/linux/host.toml.example` 只是模板，留在仓库供 PC 侧复制，不放进 Edge 部署包。

```powershell
New-Item -ItemType Directory -Path _local -Force | Out-Null
if (-not (Test-Path _local/host.toml)) {
  Copy-Item deploy/linux/host.toml.example _local/host.toml
}
```

编辑 `_local/host.toml`，替换示例用户名、路径和 CA 文件位置。示例：

```toml
mode = "host"
name = "SmartCar"
listen = "127.0.0.1"          # Host 只能监听回环；Settings 会拒绝非回环地址
port = 8765
data_dir = "D:/work/SmartCarDebug-E18/_local/host-remote"
remote_ca = "D:/work/SmartCarDebug-E18/_local/certs/ca.crt"
```

- 想保留原来的方案和索引，`data_dir` 用当前 Host 的目录；想干净测试，改用例如
  `D:/work/SmartCarDebug-E18/_local/host-remote`，启动后重新导入 AXF。
- 用私有 CA/自签证书时必须配置 `remote_ca`；只有公网受信任证书才可省略。
- 启动（在已安装网关包、或设置好 `PYTHONPATH=gateway` 的仓库根目录；本机
  `python` 不在 PATH 时用绝对路径 `<PY>`）：

```powershell
& $Py -m smartcar_debug --mode host --config _local/host.toml --no-browser
```

核对生效情况：

```powershell
curl.exe -fsS http://127.0.0.1:8765/api/v1/health
# 记录 instance_id 和监听 PID，确认不是被复用的旧 Host
Invoke-RestMethod http://127.0.0.1:8765/api/v1/health | Select-Object instance_id,mode,edge_id
```

浏览器打开 `http://127.0.0.1:8765/`，确认顶部显示“本机工作台 · Host”。先启动
Host 再开插件；若端口已被旧实例占用，先确认没有其他使用者再切换实例，并检查
`health.instance_id` 是否变化。

### 2.5 PC 防火墙

路径 C 的控制、日志和索引走 HTTPS；实时样本由 Edge 主动发 UDP 到 Host 临时端口。

- 允许 PC 访问 `<EDGE_IP>:<EDGE_PORT>/tcp`（出站通常默认允许）。
- 允许 Edge 向 PC 回发 UDP；Windows 首次弹出 Python 防火墙提示时勾选“专用网络”，
  或为运行 Host 的 `python.exe` 添加专用网络入站规则。UDP 被拦时 `/devices` 仍
  可能显示在线，但 Watch 数值不更新。
- Host 本身只监听 `127.0.0.1`，不要把 Host 的 8765 对局域网开放来替代 Edge 的
  HTTPS 入口。

## 3. 香橙派侧部署

### 3.1 系统和网络

确认系统为 ARM64 Linux、Python 3.11+，并给香橙派固定 IPv4（DHCP 保留或静态地址）：

```bash
uname -m
python3 --version
hostname -I
ip -4 addr
timedatectl
```

`uname -m` 应为 `aarch64`；`python3 --version` 应至少为 3.11。若系统自带版本较低，
先安装 `python3.11`（或项目可用的 3.11+），后面用对应的 `python3.11 -m venv`，
systemd 的 `ExecStart` 仍指向 venv 里的 Python。时钟要准确，否则 TLS 证书可能
被判定未生效或过期。`ip -4 addr` 必须能在本机看到配置中要写入的 `<EDGE_IP>`。

### 3.2 打包、白名单和安装

香橙派不需要整个 `E18/`、`libraries/`、`build/`，也不需要网关源码目录。**只发送
打包脚本生成的 wheel、Edge 示例、systemd 单元和说明**。在 PC 仓库根目录执行：

```powershell
$Py = '<PY>'
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\deploy\linux\package-edge.ps1 -Python $Py
```

脚本的行为和产物：

- 从白名单源文件构建纯 Python wheel（`gateway/smartcar_debug/*.py` 和
  `web/*.html|*.js|*.css`），临时目录内构建，不改仓库源文件，也不需要联网。
- 校验 wheel：必须包含全部模块和 **7 个 web 静态资源**（`index.html`、`logs.html`、
  `logs.js`、`workbench.js`、`workbench.css`、`annotations.js`、`annotations.css`），且不得包含 `_local`、证书/私钥、
  `*.sqlite*`、`*.mcap`、`__pycache__`、`*.pyc`、`*.toml` 配置等。失败时脚本非零退出。
- 生成部署包，只含以下文件（外加 `SHA256SUMS.txt`）：

```text
dist/edge/smartcar-edge-<VER>/
  smartcar_debug-<VER>-py3-none-any.whl
  deploy/linux/edge.toml.example
  deploy/linux/smartcar-debug.service
  docs/porting/orangepi-deploy-checklist.md
  docs/porting/orangepi.txt
  SHA256SUMS.txt
dist/edge/smartcar-edge-<VER>.tar.gz
```

- 部署包**只有**上面这些说明和文件；`HANDOFF.md`、审计计划、`rt1064.txt` 和
  `deploy/linux/host.toml.example`（PC 侧 Host 模板）留在仓库，不随 Edge 包发送。
- 校验 tar.gz 的条目与同一白名单一致，生成 `SHA256SUMS.txt`。默认拒绝覆盖已存在的
  同版本产物；确认要重新生成时显式加 `-Overwrite`（只替换本次生成的
  `dist/edge/smartcar-edge-<VER>*`，不碰其他文件）。也可用 `-OutputDir` 指定其他
  输出目录（`dist/` 已被忽略）。
- 脚本自身不访问香橙派、不修改 `/opt`、`/etc`、`/var/lib`，也不删除任何已有部署。

先核对待发送内容，再传输：

```powershell
tar.exe -tzf dist/edge/smartcar-edge-<VER>.tar.gz
Get-FileHash dist/edge/smartcar-edge-<VER>.tar.gz -Algorithm SHA256
scp dist/edge/smartcar-edge-<VER>.tar.gz orangepi@<EDGE_IP>:/tmp/
```

在香橙派上解包到**新建**的 release 目录，不解压到并覆盖旧的 `/opt/smartcar-debug/app`，
不改动已有 `/etc/smartcar-debug` 和 `/var/lib/smartcar-debug`：

```bash
VER=<VER>
REL="/opt/smartcar-debug/releases/smartcar-edge-$VER-$(date +%Y%m%d-%H%M%S)"
sudo install -d -m 0755 "$REL"
sudo tar -xzf /tmp/smartcar-edge-$VER.tar.gz -C "$REL" --strip-components=1 --no-same-owner
(cd "$REL" && sha256sum -c SHA256SUMS.txt)
```

`sha256sum -c` 应全部显示 `OK`；若有失败立即停，不要安装。然后准备 venv（不要删除
已有 venv、旧 wheel 或旧配置；需要回退时保留原包）：

```bash
test -x /opt/smartcar-debug/venv/bin/python || sudo python3 -m venv /opt/smartcar-debug/venv
sudo /opt/smartcar-debug/venv/bin/python -m pip install --upgrade pip
sudo /opt/smartcar-debug/venv/bin/python -m pip install "$REL/smartcar_debug-$VER-py3-none-any.whl"
```

有外网时上面的 `pip install --upgrade pip` 可执行；离线环境跳过升级，改用下方
离线 wheelhouse 命令。

验证安装：

```bash
/opt/smartcar-debug/venv/bin/python -m smartcar_debug --help
/opt/smartcar-debug/venv/bin/python -m pip show smartcar-debug
/opt/smartcar-debug/venv/bin/python -m pip check
sudo -u smartcar /opt/smartcar-debug/venv/bin/python - <<'PY'
from pathlib import Path
import smartcar_debug

pkg = Path(smartcar_debug.__file__).parent
web = pkg / "web"
expected = {"index.html", "logs.html", "logs.js", "workbench.js", "workbench.css",
            "annotations.js", "annotations.css"}
actual = {p.name for p in web.iterdir() if p.is_file()}
assert expected <= actual, f"missing web assets: {sorted(expected - actual)}"
bad = [str(p.relative_to(pkg)) for p in pkg.rglob("*") if p.is_file()
       and "__pycache__" not in p.parts
       and p.suffix in {".pem", ".key", ".crt", ".sqlite", ".sqlite3", ".mcap"}]
assert not bad, f"unexpected local/secret files in installed package: {bad[:5]}"
print("installed package:", pkg)
print("web assets:", sorted(expected & actual))
PY
```

- wheel 依赖 `pyelftools`、`pyserial`、FastAPI、uvicorn、httpx 及其传递依赖；有网时
  `pip install` 自动解析。**无外网时**要在与目标板同架构、同 Python 版本的环境
  预先准备离线 wheelhouse，再执行
  `pip install --no-index --find-links <wheelhouse> "$REL/smartcar_debug-$VER-py3-none-any.whl"`；
  不要把 Windows wheel 直接拷给 ARM64。`python3 -m venv` 若缺 `ensurepip`，先在
  系统包管理器安装对应的 `python3-venv`。
- 打包脚本和白名单是本次验证范围；实际 ARM64 安装与依赖解析仍需按 §11 复验。

### 3.3 服务账户和串口

先停止 PC 上的 Host/串口终端，确认它不再占用 COM 口，然后拔下接到 PC 的 USB 线，
插到香橙派。等待枚举后：

```bash
dmesg | tail -n 30
ls -l /dev/ttyACM* 2>/dev/null
ls -l /dev/serial/by-id/
getent group dialout
```

优先使用 `/dev/serial/by-id/...` 的稳定路径，不要依赖可能变化的 `/dev/ttyACM0`。
如果 `/dev/serial/by-id/` 不存在，先确认 CDC 设备已枚举，再核对 `/dev/serial/by-path/`
或部署专用稳定别名；**该路径必须解析到网关能枚举到的同一个串口设备**，不能直接
拿调试探针串口代替。用服务账户和 venv 中的 pyserial 验证：

```bash
SERIAL=/dev/serial/by-id/<USB_BY_ID>
sudo -u smartcar /opt/smartcar-debug/venv/bin/python - "$SERIAL" <<'PY'
import os, sys
from serial.tools import list_ports
target = os.path.realpath(sys.argv[1])
print("resolved:", target)
matches = [(p.device, p.description) for p in list_ports.comports()
           if os.path.realpath(p.device) == target]
print("gateway sees:", matches)
assert matches, "gateway cannot enumerate the resolved serial device"
PY
```

创建专用账户并授予串口组权限：

```bash
sudo useradd --system --user-group --home-dir /var/lib/smartcar-debug \
  --shell /usr/sbin/nologin smartcar 2>/dev/null || true
sudo usermod -aG dialout smartcar
id smartcar
```

`deploy/linux/smartcar-debug.service` 已包含 `SupplementaryGroups=dialout`；手工前台
运行时仍需该账户本身属于 `dialout`（用户组变更后要重新启动服务/重新登录）。
串口占用检查见 §4；不要把同一物理串口同时交给 Host、前台进程和 systemd 服务。

### 3.4 证书、目录和 Edge 配置

把 CA 签发的服务器证书和车端生成的私钥装到 `/etc/smartcar-debug/`。Edge 只需要
服务器证书和私钥，**不需要 CA 私钥，也不需要把 `ca.crt` 配进 Edge**：

```bash
sudo install -d -m 0750 -o root -g smartcar /etc/smartcar-debug
sudo install -d -m 0750 -o smartcar -g smartcar /var/lib/smartcar-debug
sudo install -m 0640 -o root -g smartcar ~/smartcar-certs/car-01.crt /etc/smartcar-debug/car-01.crt
sudo install -m 0640 -o root -g smartcar ~/smartcar-certs/car-01.key /etc/smartcar-debug/car-01.key
```

已有 `/etc/smartcar-debug/edge.toml` 时**不要覆盖**；先备份并合并修改。首次安装可从
release 的示例复制，再编辑：

```bash
[ -e /etc/smartcar-debug/edge.toml ] || sudo install -m 0640 -o root -g smartcar "$REL/deploy/linux/edge.toml.example" /etc/smartcar-debug/edge.toml
sudo cp -a /etc/smartcar-debug/edge.toml "/etc/smartcar-debug/edge.toml.bak.$(date +%s)"
sudoedit /etc/smartcar-debug/edge.toml
```

配置示例（`<...>` 必须替换；不要把原始 token 写进去）：

```toml
mode = "edge"
edge_id = "car-01"
name = "一号车"
listen = "192.168.1.50"
port = 8765
data_dir = "/var/lib/smartcar-debug"
serial_port = "/dev/serial/by-id/<USB_BY_ID>"
baud = 115200

tls_cert = "/etc/smartcar-debug/car-01.crt"
tls_key = "/etc/smartcar-debug/car-01.key"

[pairing]
pc-host = "<TOKEN_HASH>"
browser-phone = "<TOKEN_HASH>"

# 自动保留/清理（新；默认 enabled=true）。重要数据先 PC 归档！
[retention]
enabled = true
keep_recent_sessions = 10     # 最近 10 个会话整会话保护
interval_seconds = 300        # 启动先跑一次，之后每 300 s
trigger_ratio = 0.80          # 录制总量 >= record_quota 80% 才触发
target_ratio = 0.70           # 清理到预计 <= 70% 配额
min_free_bytes = 4294967296   # free < 4 GiB 也触发（与 record_min_free=1 GiB 分开）
archive_required = false      # false=允许删未归档旧 completed 会话（数据会丢失）
```

- `listen` 写**明确的车端局域网 IP**，不是 `127.0.0.1`。示例文件的 `127.0.0.1`
  只适合板上本机预检；写成回环时 PC 访问不到。绑定的是精确地址而不是 `0.0.0.0`，
  所以改成 LAN IP 后，板上也要用该 IP（或另配回环监听）访问，不能用
  `127.0.0.1:8765`。
- `host.toml.example` 的 `listen` 仍保持 `127.0.0.1`；Host 只监听回环，Settings
  会拒绝其他地址。Edge 才需要实际 LAN 地址。
- `edge_id` 必须与 Host/VS Code 输入的值完全一致；改 IP 时保持 `edge_id` 不变，
  只改证书 SAN、`listen` 和连接地址。
- `[pairing]` 的键只是客户端名，值是各自 `<TOKEN>` 的 SHA-256（64 位小写十六进制），
  不是原始 token。新增客户端就加一行并重启；撤销就删除对应行并重启。
- 新增/撤销配对不需要改数据目录。不要直接删除 `edge_id` 或整个数据目录。
- `data_dir` 与 systemd 的 `StateDirectory=smartcar-debug` 对应
  `/var/lib/smartcar-debug`。数据库、索引、录制都在这里；部署前确认磁盘空间并
  备份原数据目录（停服状态下备份）。
- `serial_port` 必须是 §3.3 看到的真实稳定路径；配置写错时服务会重试，但不会
  随便换口。
- 证书和私钥 `0640 root:smartcar`；私钥不能让其他用户可读，`/etc/smartcar-debug`
  目录 `0750 root:smartcar`。修改配置或证书后执行
  `sudo systemctl restart smartcar-debug`。
- `[retention]` 是可选表；**不写也会按默认值启用自动清理**。短键是推荐写法，完整
  `Settings` 字段名（如 `retention_enabled`、`retention_interval_seconds`、
  `retention_trigger_ratio`、`retention_target_ratio`、`retention_min_free_bytes`）
  也可作为别名；未知键/重复键/非法值会让 `Settings.load` 直接失败（服务起不来）。
  **默认 `archive_required=false` 会真实删除未归档旧数据**，详见 §3.7。

### 3.5 systemd 服务

`deploy/linux/smartcar-debug.service` 默认对应：

- 程序：`/opt/smartcar-debug/venv/bin/python`
- 配置：`/etc/smartcar-debug/edge.toml`
- 账户：`smartcar`
- 数据：`/var/lib/smartcar-debug`

如果路径改了，编辑单元中的对应行后再安装。已有单元先备份，不静默覆盖：

```bash
UNIT_SRC="$REL/deploy/linux/smartcar-debug.service"
if [ -e /etc/systemd/system/smartcar-debug.service ]; then
  sudo cp -a /etc/systemd/system/smartcar-debug.service "/etc/systemd/system/smartcar-debug.service.bak.$(date +%s)"
fi
sudo install -m 0644 "$UNIT_SRC" /etc/systemd/system/smartcar-debug.service
sudo systemctl daemon-reload
sudo systemctl enable --now smartcar-debug
sudo systemctl status smartcar-debug --no-pager
sudo journalctl -u smartcar-debug -b -n 60 --no-pager
```

首次排错时可以停掉服务后手工前台运行（必须先停服务，避免两个进程抢串口）：

```bash
sudo systemctl stop smartcar-debug
sudo -u smartcar /opt/smartcar-debug/venv/bin/python -m smartcar_debug \
  --mode edge --config /etc/smartcar-debug/edge.toml --no-browser
```

看到服务启动并进入串口连接流程后，按 `Ctrl+C` 退出前台，再重新
`sudo systemctl start smartcar-debug`。修改配置或证书后执行
`sudo systemctl restart smartcar-debug`。

**`systemctl active (running)` 只代表进程在跑**；它不代表串口已打开、MCU 已握手、
索引已匹配或数据在刷新。四者的核对见 §4。

### 3.6 香橙派防火墙

```bash
sudo ufw allow 8765/tcp
sudo ufw allow 22/tcp
sudo ufw status
```

若没有启用 ufw 可跳过；但必须确认 PC 能访问 `<EDGE_IP>:8765/tcp`。Edge 到 PC 的
UDP 回发一般由出站默认规则放行；若换到默认拒绝的防火墙，需要单独放行到 PC 的
UDP 端口。不要为了绕过 TLS/CA 把 Edge 改成明文对公网监听。

### 3.7 自动保留/清理（retention，2026-12-16 新实现）

> **先看风险**：默认 `archive_required=false`，达到阈值时会**整会话删除**最旧的
> `completed` 会话——**包括该会话的最后一段；单段短会话也会被清理**；未归档的数据
> 会被真实删除，**不可从本机恢复**。重要数据请先按 PC 归档流程备份，或设
> `archive_required=true`、调大 `keep_recent_sessions`，必要时 `enabled=false`。
> 本功能不会把删除当作“安全可恢复”，也没有远程删除 API。

**做什么 / 何时触发**

- `retention_service.py` 由网关 `app.py` lifespan 启动和停止；默认
  `retention_enabled=True`、启动后立即跑一次，之后每 `retention_interval_seconds=300`
  秒跑一次。只读状态接口 `GET /api/v1/retention`；没有 UI/CLI/远程触发删除入口。
- 只有同时满足以下条件的会话才可能被整会话删除：`status="completed"` 且
  `incomplete=false`、有 `stopped_at`、非活动（含当前 recorder session）、不在最近
  `keep_recent_sessions`（默认 10）个会话内、会话全部段存在/完整/无 corrupt/无
  `.mcap.incomplete`/有合法文件名，并且 `archive_required=true` 时已确认归档。
  `incomplete`/`stopped`/`failed`/`corrupt`/`missing` 会话与任何 `.mcap.incomplete`
  文件**不会被自动清理**（会长期占空间，需人工/后续处理）。
- 触发条件二选一：录制总量 `>= record_quota × trigger_ratio`（默认 80%），或
  recordings 所在文件系统 `free < retention_min_free_bytes`（默认 4 GiB，与 Recorder
  自己的 `record_min_free=1 GiB` 停止阈值分开）。清理按最旧会话优先，整会话删除直到
  预计占用 `<= quota × target_ratio`（默认 70%）或没有合格会话；不会拆会话。
- 文件先同卷移入 `recordings/.retention-trash`，再在一个 SQLite 事务中删除
  `history_sessions`/`segments`/`events`/`param_changes`/`variables` 行；失败会回滚
  文件+事务（不半删）。路径必须落在 recordings 根内（拒绝 `..`/绝对路径/符号链接/
  额外未索引文件），删除前会用最新 History+文件系统复验状态。崩溃残留在下次 run
  开始时按 DB 是否已提交恢复/清理。
- 审计：`/var/lib/smartcar-debug/retention-audit.jsonl`（每次 run、每会话
  deleted/skipped/failed、trash 恢复）与 `smartcar_debug.retention` logger；状态含
  `error`/`errors`/`skipped`/`audit_error`。`capabilities` **未增加 retention**，
  仍 15 项。

**默认配置（`[retention]`，可原样放到 `/etc/smartcar-debug/edge.toml`）**

```toml
[retention]
enabled = true
keep_recent_sessions = 10
interval_seconds = 300
trigger_ratio = 0.80
target_ratio = 0.70
min_free_bytes = 4294967296   # 4 GiB
archive_required = false      # 允许删除未归档的旧 completed 会话；数据会丢失
```

- 不写 `[retention]` 也按以上默认值启用；要**停用**：`enabled = false` 并重启
  `sudo systemctl restart smartcar-debug`（或回退配置备份后重启）。**只改 `keep_recent_sessions`
  或阈值不会删除已删数据**；重要数据先归档。
- `archive_required=true` 时只删“已确认归档”的会话；但当前 History 没有
  `archived_at` 落库/PC 归档回传链路，也没有注入归档 provider，所以生产开启它后
  **不会删除任何会话**（安全，但清理等于停用），直到后续归档确认链路落地。
- 配置不合法（如 target > trigger、负值、未知键）会让 `Settings.load` 失败、服务
  无法启动；修改配置后按 §3.5 重启并用 §4 预检。建议重启前备份
  `/etc/smartcar-debug/edge.toml` 与数据目录（停服备份）。

**上线后如何查状态（只读）**

```bash
# Edge 本机（TLS 也可加 --cacert；配对要求按实际配置）
curl -fsS --cacert /etc/smartcar-debug/ca.crt \
  https://<EDGE_IP>:8765/api/v1/retention | python3 -m json.tool
# 或 PC 上
curl.exe -fsS --cacert <CA_CRT> https://<EDGE_IP>:8765/api/v1/retention
```

- 路由为匿名只读（不返回路径/样本，无删除/触发 API；`POST` 返回 405）。关注：
  `enabled=true`、`started/running`、`interval_seconds=300`、`keep=10`、
  `quota=17179869184`、`policy.min_free_bytes=4294967296`、
  `policy.archive_required=false`、`policy.whole_sessions=true`、`error=""`、
  `last_run`（启动后应有值）、`ratio`（约 1.5 MB / 16 GiB ≈ 0.0001）、`deleted=0`
  （当前数据量远低于阈值；`eligible` 可能非 0 但 `triggered=false` 不删）、`free`
  约 39 GB。
- `deleted`/`deleted_bytes`/`bytes` 是进程启动以来累计；`last_deleted`/
  `last_deleted_bytes`/`deleted_sessions` 是最近一次 run 的结果；`errors`/`skipped`
  是最近一次 run 的逐会话明细；`error` 为 run 级/失败摘要。完整字段见
  [保留与归档策略设计](../保留与归档策略设计.md) §10.5。
- 上线验证**不要**为了触发清理而在生产板制造 80% 占用或 <4 GiB 空间；用仓库测试
  的临时目录/小 quota 验证即可。确需真机触发时先归档并获授权，临时调小
  `record_quota` 或 `keep_recent_sessions`，观察 `deleted_sessions`、审计文件与
  `/api/v1/history/*`；已删数据只能从 PC 归档恢复。
- 排错：`sudo journalctl -u smartcar-debug -b -n 100 --no-pager` 看 retention/
  history 错误；`tail -n 20 /var/lib/smartcar-debug/retention-audit.jsonl`；确认
  `[retention]` 在顶层表区（不要写进 `[pairing]` 表内）；确认以 `smartcar` 账户对
  `/var/lib/smartcar-debug` 与 recordings 可写。

## 4. 配置预检（用服务账户，启动前和变更后都做）

`Settings.load` 只校验 TOML 语法和少量字段约束；`systemctl active` 只看进程。
部署前后应以 **smartcar 服务账户真实执行** `Settings.load`，并检查占位值、数据目录
读写、串口组/权限/占用、TLS 文件可读和监听 IP 已分配。先确认目录和账户（已按
§3.3/§3.4 创建）：

```bash
id smartcar
getent group dialout
sudo install -d -m 0750 -o smartcar -g smartcar /var/lib/smartcar-debug
```

在香橙派上以服务账户运行预检脚本：

```bash
sudo -u smartcar /opt/smartcar-debug/venv/bin/python - <<'PY'
import grp
import ipaddress
import os
import re
import stat
import subprocess
from pathlib import Path

from smartcar_debug.settings import Settings

CONFIG = Path("/etc/smartcar-debug/edge.toml")
s = Settings.load(CONFIG)
print("mode/listen/port:", s.mode, s.listen, s.port)
print("edge_id/name/demo:", s.edge_id, s.name, s.demo)
assert s.mode == "edge", "mode must be edge"
assert s.edge_id and not s.demo, "stable edge_id is required and demo must be false"
raw = CONFIG.read_text(encoding="utf-8")
assert "REPLACE_" not in raw and "CHANGE_ME" not in raw, "placeholder still present in edge.toml"
assert s.serial_port and s.baud, "serial_port and baud are required"

# 1) listen 必须是本机已分配的地址；LAN 部署需要实际私有 LAN IP。
out = subprocess.check_output(["ip", "-4", "-o", "addr", "show"], text=True)
assigned = set(re.findall(r"\binet\s+(\d+\.\d+\.\d+\.\d+)/", out))
print("assigned IPv4:", sorted(assigned))
loopback = s.listen in {"127.0.0.1", "::1"}
if loopback:
    print("WARN: listen is loopback; local smoke only. Path B/C needs the actual LAN IP and matching cert SAN.")
else:
    assert s.listen not in {"0.0.0.0", "::"}, "use an explicit LAN IP for listen, not a wildcard"
    addr = ipaddress.ip_address(s.listen)
    assert addr.is_private and not addr.is_loopback, "Edge listen must be a private LAN address"
    assert s.listen in assigned, f"listen {s.listen} is not assigned to this host: {sorted(assigned)}"

# 2) 数据目录必须存在，且服务账户可读写。
data = Path(s.data_dir)
assert data.is_dir(), f"data_dir does not exist: {data}"
assert os.access(data, os.R_OK | os.W_OK | os.X_OK), f"data_dir is not writable: {data}"
probe = data / ".preflight-write-test"
probe.write_text("ok", encoding="utf-8")
probe.unlink()
print("data_dir writable:", data)

# 3) 串口路径、解析后的真实设备、组权限与实际读写。
serial = Path(s.serial_port)
try:
    real = serial.resolve(strict=True)
except OSError as exc:
    raise SystemExit(f"serial path does not resolve: {serial}: {exc}")
print("serial:", serial, "->", real)
assert os.access(real, os.R_OK | os.W_OK), "smartcar cannot read/write the serial device; check dialout group/ACL"
known = {g.gr_gid: g.gr_name for g in grp.getgrall()}
groups = sorted({known.get(gid, str(gid)) for gid in os.getgroups()})
print("effective groups:", groups)
if "dialout" not in groups:
    print("WARN: 'dialout' not in effective groups; verify the device group and unit permissions")
print("serial access: OK")

# 4) HTTPS 证书/私钥可读，配对哈希格式正确；LAN 部署必须有 TLS。
if not loopback:
    assert s.tls_cert and s.tls_key, "LAN Edge requires tls_cert and tls_key"
if s.tls_cert or s.tls_key:
    for label, value in (("tls_cert", s.tls_cert), ("tls_key", s.tls_key)):
        p = Path(value)
        assert p.is_file() and os.access(p, os.R_OK), f"{label} is not readable by smartcar: {p}"
        print(label, "readable:", p)
    key_mode = stat.S_IMODE(Path(s.tls_key).stat().st_mode)
    assert key_mode & 0o007 == 0, f"tls_key must not be world-accessible: {oct(key_mode)}"
    print("tls_key mode:", oct(key_mode))
assert s.pairing, "no [pairing] entries; remote edit/index upload cannot be paired"
assert all(re.fullmatch(r"[a-f0-9]{64}", value) for value in s.pairing.values()), \
    "each [pairing] value must be 64 lowercase hex SHA-256"
print("paired client names:", sorted(s.pairing))
print("PREFLIGHT OK")
PY
```

再核对串口占用和证书 SAN（`fuser` 来自 psmisc；没有时可用 `lsof` 或省略并人工核对）：

```bash
# 服务停止时：应无持有者；服务运行时：只应有一个 smartcar-debug 服务进程持有
SERIAL_REAL=$(readlink -f /dev/serial/by-id/<USB_BY_ID>)
sudo fuser -v "$SERIAL_REAL" 2>&1 || true
# 端口应只有本服务在监听；系统若用其他端口，替换 8765
sudo ss -ltnp 'sport = :8765'
# 核对证书 SAN 含实际访问 IP/DNS、有效期正常
openssl x509 -in /etc/smartcar-debug/car-01.crt -noout -subject -dates -ext subjectAltName
```

- 服务停止时 `fuser` 输出应为空；若仍有其他进程持有串口，先找出并停掉占用者，
  不要启动服务。服务运行时只允许一个 `smartcar-debug` 进程持有，不要同时手工前台
  运行。`fuser` 需要相应权限，普通用户可能看不到其他 UID 的进程；用 `sudo` 运行。
- 预检脚本只验证配置、权限和当前主机状态，不代替 HTTP 握手。若 `listen` 为回环，
  脚本会警告；要进行路径 B/C，改成实际 LAN IP 并重签包含该 IP 的证书后再跑一次。
- `Settings.load` 成功不等于服务启动成功；下一步还要看 systemd 日志、health 和
  devices。

### 4.1 四个状态必须分开判断

| 状态 | 含义 | 当前可用的核对方式 |
| --- | --- | --- |
| 进程在线 | systemd 进程在跑、监听端口可连 | `systemctl is-active smartcar-debug`、`journalctl`、`/api/v1/health` 可达 |
| MCU 在线 | Edge 已打开正确串口并与当前 MCU 完成 v2 握手 | `/api/v1/devices` 中**恰好一个** `online=true`，`protocol=2`，`build_id` 非空；串口打开本身不算 |
| 索引匹配 | 活动索引来自当前固件，变量地址可用 | `devices[0].active_index` 非空，对应索引的 `build_id` 等于握手值；`/api/v1/health.parses` 只在首次解析新 artifact 时增加 |
| 数据新鲜 | 有采样需求且最近仍在收到样本 | 添加至少一项 Watch/采样需求后，连续读取 `/api/v1/latest` 或远程 `counters.udp_packets`；当前没有统一的 `last_sample_age_ms` 字段 |

- 只看 `systemctl active` 会把“进程在跑但串口打不开/未握手”误判为成功。
- `/api/v1/devices` 的 `online=true` 只代表 MCU 握手在线；没有订阅时显示“空闲”
  属于正常，不代表有数据。静态测试值可能不变化，应使用会变化的测试量或远程
  `udp_packets` 增量判断。
- 当前设备快照没有统一的 `index_state`、`last_sample_age_ms` 等字段；这些属于
  §0.2 的后续项，不要按不存在的字段写验收脚本。
- 预检脚本中回环监听仅用于板上本机预检；路径 B/C 必须在 `listen=<EDGE_IP>`、
  HTTPS/CA 和配对都就绪后进行。

## 5. 固件身份：三来源自动核对

首次接入、每次换固件或重编译后，先运行下面的命令。它读取三个来源并明确比较：

1. 本次 AXF 原始字节的 SHA-256（artifact）；
2. 配套 `E18-log-index.json` 的 `build_id`、`artifact_sha256`（接口索引中对应字段名
   `artifact`）和 eligible 调用点数；
3. 当前 `/api/v1/devices` 中在线设备的握手 `build_id`。

```powershell
$Py = '<PY>'
$Axf = 'E18\out\E18\e18_freertos_debug\E18.axf'
$LogJson = 'E18\out\E18\e18_freertos_debug\E18-log-index.json'
$EdgeUrl = 'https://<EDGE_IP>:8765'
$CaCrt = 'D:\work\SmartCarDebug-E18\_local\certs\ca.crt'
@'
import hashlib, json, ssl, sys, urllib.request
from pathlib import Path

axf, log_json, edge_url, ca = sys.argv[1:5]
artifact = hashlib.sha256(Path(axf).read_bytes()).hexdigest()
catalog = json.loads(Path(log_json).read_text(encoding="utf-8"))
ctx = ssl.create_default_context(cafile=ca)
with urllib.request.urlopen(edge_url.rstrip("/") + "/api/v1/devices", context=ctx, timeout=5) as response:
    devices = json.load(response)
online = [d for d in devices if d.get("online")]

print("SOURCE 1  AXF SHA-256      :", artifact)
print("SOURCE 2  log JSON         : build_id=%s artifact_sha256=%s eligible_sites=%s" % (
    catalog.get("build_id"), catalog.get("artifact_sha256"),
    sum(1 for s in catalog.get("sites", []) if s.get("eligible") is True)))
print("SOURCE 3  device handshake :", [(d.get("device_id"), d.get("build_id"),
                                          d.get("session_id"), d.get("active_index")) for d in online])
print("all devices               :", [(d.get("device_id"), d.get("online"), d.get("build_id")) for d in devices])

problems = []
if catalog.get("format") != "smartcar-log-index" or catalog.get("version") != 1:
    problems.append("log JSON is not smartcar-log-index v1")
if len(online) != 1:
    problems.append("online device count is not 1 (got %d); resolve multiple/offline entries first" % len(online))
if artifact != catalog.get("artifact_sha256"):
    problems.append("AXF SHA-256 does not equal log JSON artifact_sha256")
if len(online) == 1 and catalog.get("build_id") != online[0].get("build_id"):
    problems.append("log JSON build_id does not equal device handshake build_id")
if problems:
    print("MISMATCH:")
    for problem in problems:
        print(" -", problem)
    print("STOP: do not import, bind, request control or write; do not operate on wrong addresses.")
    raise SystemExit(1)
print("MATCH: all three sources agree. Continue with import/bind and verify active_index.")
'@ | & $Py - $Axf $LogJson $EdgeUrl $CaCrt
```

- 退出码为 `0` 且显示 `MATCH` 才继续；任一来源不一致时脚本先打印三个来源，再打印
  `MISMATCH` 并以 `1` 退出。此时**停止**：不导入索引、不绑定、不申请控制、不写入，
  更不能按旧地址操作。记录三个来源和 `session_id`，排查板上运行的是否是本次构建。
- 当前界面只会在绑定/导入时给出单个错误（例如“索引已保存为候选，运行中的固件
  标识不同”“日志目录的固件标识与当前设备不匹配”），**三来源集中展示并自动禁用
  操作是后续项**；在它实现前，以本命令的输出为准。
- `artifact_sha256` 必须等于 AXF 字节哈希。日志接口错误的常见原因是 JSON 不是同一次
  构建生成的；重跑构建的 `--target all` 后重新导入，不要手改 JSON。
- 握手只报告 `build_id`，不报告 artifact 哈希；AXF 与 JSON 的 artifact 对应关系由
  SHA-256 校验，Active index 的 artifact 绑定后再核对。
- 构建 ID 自 2026-12-15 起由构建前输入指纹自动生成（见 §0.1 与 rt1064.txt），不再
  由 LOG/ISR 开关位常量决定；但指纹只覆盖 29 个受管输入，且增量恢复源码且 mtime
  倒退可以产出同 ID 混合 AXF。重编后若出现同 `build_id` 但 AXF 哈希不同、旧日志
  目录无法匹配或变量地址不对，按 §9 处理，不要清库掩盖；需要烧录时先做 §0.1 的
  全量重建与四元组复核。
- 上述三来源只覆盖 AXF 字节 / 日志绑定 / 握手 `build_id`，**不覆盖变量索引 digest、
  变量数和 `test_instance.x`**。用于烧录门禁时还须按 §0.1 复核 `parse_artifact(AXF)`
  的索引 digest、变量数、`test_instance.x` 和无 probe，并确认全量构建日志；本流程
  只做部署接入，不执行烧录。

## 6. 路径 B：浏览器直连 Edge（固定操作顺序）

先完成 §3 部署和 §4 预检，并确认 Edge 已用实际 LAN 地址、HTTPS 证书和配对配置启动。
以下顺序不要调换；**未配对完成前不要上传 AXF**（Edge 的 `require_edit` 会拒绝未配对
的远端上传）。

1. **网络连通。** 在 PC 上验证 CA 信任下的 HTTPS 可达：

   ```powershell
   $EdgeUrl = 'https://<EDGE_IP>:8765'
   $CaCrt = 'D:\work\SmartCarDebug-E18\_local\certs\ca.crt'
   curl.exe -fsS --cacert $CaCrt "$EdgeUrl/api/v1/health"
   ```

   连接失败先查 IP、监听、ufw、证书 SAN 和 CA 路径（见 §9），不要靠 `-k` 跳过校验收
   继续后面的写入。

2. **身份（health/edge_id）。** 核对上一步返回中 `mode = "edge"`、`edge_id` 等于
   `<EDGE_ID>`、`demo = false`、`mcu_handshake = "v2-direct"`。这里的 `paired` 只反映
   **本次请求是否带有效 Bearer token**；匿名 health 显示 `false` 不代表浏览器未配对。

3. **HTTPS 配对。** 先在浏览器/手机信任 `ca.crt`，打开
   `https://<EDGE_IP>:8765/`；在“本车配对”填入本客户端原始 `<TOKEN>`，点“验证配对”，
   页面显示“已配对”。也可用同 token 验证：

   ```powershell
   curl.exe -fsS --cacert $CaCrt -H "Authorization: Bearer <TOKEN>" "$EdgeUrl/api/v1/health"
   # 预期 “paired”:true
   ```

   当前配对状态按页面标签页的 `sessionStorage` 保存，不跨浏览器标签页自动共享；
   日志页另有独立密钥框，见第 6 步。每个客户端使用自己的 token。

4. **设备（devices 唯一在线）。** 运行 §5 的三来源命令（读取 `/api/v1/devices`），
   确认**恰好一个** `online=true`，`protocol=2`，握手 `build_id` 与 AXF/日志 JSON
   一致；记录本次实际 `min_period`、`slots`、`param_flash`、`image`，不要沿用旧值。
   若有多个在线设备、没有任何在线设备或三来源不一致，立即停止，不进入导入/写入。
   当前设备快照可以使用 `GET /api/v1/devices` 查看。

5. **导入/绑定 AXF。** 在 Edge 页面展开“连接与固件”，在“导入 ELF / AXF”选择
   `<AXF>`，等待解析完成；在“索引”下拉选中刚导入的索引，点“绑定到设备”。顶部应
   显示“固件索引已匹配”。绑定成功需满足：设备在线且握手 `build_id` 与索引一致
   （不一致时“绑定到设备”会被禁用或返回错误）。可核对：

   ```powershell
   curl.exe -fsS --cacert $CaCrt "$EdgeUrl/api/v1/devices"
   # devices[0].active_index 非空，build_id 与握手一致
   # 索引接口当前匿名可读：GET /api/v1/indexes、/api/v1/indexes/{digest}
   ```

   `health.parses` 仅在首次解析新 artifact 时增加；同一 AXF 字节重复导入会命中缓存，
   增量为 0；不要把“解析次数没变”误判为失败。新构建、新 AXF 字节通常应增加一次。
   绑定前不要用旧索引写入。

6. **日志目录。** 先看日志接口的 `supported`：

   ```powershell
   curl.exe -fsS --cacert $CaCrt "$EdgeUrl/api/v1/logs?device_id=<在线设备ID>"
   ```

   - `supported=false`：当前板上固件未启用 LOG，停止日志验收，不要反复导入。
   - `supported=true` 且 `sites=[]`：点页面“日志”链接，在日志页面的“车端配对密钥”
     重新填入本客户端的 `<TOKEN>`（**当前日志页与主页面不共享 token，需要再填一次**），
     在“导入日志目录”选择 `<LOG_JSON>`。导入成功后 `sites` 应非空，且只包含
     `eligible=true` 调用点；按实际点数核对，不要写死点数。
   - `sites` 非空后，在日志页选调用点、设置间隔，临时订阅或保存到方案后“应用订阅”。
     索引同步不会自动把日志目录带到 Edge；目前需要在 Edge 日志页或 VS Code
     “网关: 导入日志目录”单独导入。后续统一同源会话、随索引自动同步均未实施。

7. **控制权/写入。** 只读变量、日志都正常后再申请控制权：在 Edge 页面点“申请控制权”
   （当前有效期 30 秒），在 Watch 中选专用测试变量（如 `test`），填写测试值后点
   “确认写入”；写入必须读回验证，页面显示“读回已验证”或 `writes` 中
   `state="verified"`。仅当本次握手 `param_flash=true` 且确实需要时才勾选“保存到车端
   Flash”；分别记录 RAM 读回和 Flash 结果（`flash="saved"` / `failed` / `unknown`）。
   不要写业务变量、不要用未绑定/错配的索引写入；失败或结果未知时只重新读回，不盲目
   重发。

路径 B 用于先确认 Edge 自身、串口、AXF 索引和日志目录都正常；后面路径 C 失败时，
可以先把问题缩小到 Host/网络侧。以上步骤没有在本轮真机执行；见 §11。

## 7. 路径 C：PC Host 加入远程车辆（固定操作顺序）

### 7.1 准备与加入

确认 Host 已按 §2.4 用 `_local/host.toml`（或仓库外配置）显式启动，`remote_ca` 指向
`<CA_CRT>`，并确认未被旧 Host 复用（`health.instance_id` 有变化）。然后按固定顺序
操作：

1. **网络连通。** 在 PC 上先用 CA 校验访问 `<EdgeUrl>/api/v1/health`（同 §6 第 1 步），
   确认 PC→Edge 的 TCP/TLS 正常；UDP 回程在实时数据阶段再验。
2. **身份（health/edge_id）。** 核对 `mode=edge`、`edge_id=<EDGE_ID>`、`demo=false`、
   `mcu_handshake=v2-direct`，且与即将填入 Host/VS Code 的 Edge ID 完全一致。
3. **HTTPS 配对。** 在 PC 上验证 Host 使用的 `<TOKEN>` 确实属于 Edge 的 `[pairing]`：

   ```powershell
   $EdgeUrl = 'https://<EDGE_IP>:8765'
   $CaCrt = 'D:\work\SmartCarDebug-E18\_local\certs\ca.crt'
   curl.exe -fsS --cacert $CaCrt -H "Authorization: Bearer <TOKEN>" "$EdgeUrl/api/v1/health"
   # 预期 “paired”:true；否则先修 token/配置，不要靠匿名读继续
   ```

   然后打开 `http://127.0.0.1:8765/`，展开“远程设备”，填写：车辆别名（如 `car-01`）、
   车端地址 `https://<EDGE_IP>:8765`、Edge ID `<EDGE_ID>`、配对密钥 `<TOKEN>`，点击
   “加入本地工作台”。VS Code 入口：执行命令 `SmartCar: 加入远程车端`（或“网关串口”
   菜单里的“加入远程车端”），按提示输入相同四项。当前实现中 Host 用此 token 做后续
   索引上传、日志/控制和配对；若 token 错误，匿名 GET 可能仍成功，必须用上一步确认
   `paired=true`，否则写入阶段会得到 403。加入成功后设备应出现在列表并自动选中。

4. **设备（devices 唯一在线）。** 检查 Host 本地 API：

   ```powershell
   Invoke-RestMethod http://127.0.0.1:8765/api/v1/devices | ConvertTo-Json -Depth 6
   ```

   预期有且只有一个 `source="remote"` 的设备，`online=true`、`build_id` 与 Edge 一致，
   `protocol=2`；同时用 §5 命令直接核对 Edge 的在线设备数、AXF、日志 JSON 和握手
   `build_id` 三来源。若 Edge 有多个在线目标或三来源不一致，停止（见 §5）。当前
   远端快照要求最多一个设备；两个在线目标会被拒绝或显示异常。

5. **导入/绑定 AXF。** 在 Host 网页“连接与固件”选择 `<AXF>` 导入，再选索引点
   “绑定到设备”（或在 VS Code 导入固件后按提示绑定）。Host 解析后只向 Edge 同步
   **可移植索引**；绑定接口会校验索引 `build_id` 等于 Edge 握手值。核对：

   - Host `/api/v1/devices` 中该远程设备 `active_index` 非空、`build_id` 一致；
   - Edge `/api/v1/devices` 出现 `active_index`，`health.parses` **不应因这次索引
     同步而增加**（增量应为 0；首次在 Edge 本地解析 AXF 才可能增加）；
   - 若 Edge 已在路径 B 导入并绑定当前 AXF，Host 会复用/拉取该活动索引，不必重复解析；
   - 若绑定报“车端固件标识与本机索引不匹配”“找不到本机索引”等，停止并回到 §5，
     不要改用旧索引或清库。

6. **日志目录。** 当前 C 的索引同步**不会自动同步日志目录**；需要在 Edge 日志页面
   导入，或在 VS Code 选中远程设备后执行“网关: 导入日志目录”，选择同一份
   `<LOG_JSON>`。直接访问 Edge 日志页时仍有独立“车端配对密钥”框，要再填一次本客户端
   token；经 Host 本机页面/VS Code 的日志通道由 Host 持有远程凭据。导入后核对：

   - Edge `/api/v1/logs?device_id=...` 中 `supported`、`sites` 与 eligible 数；
   - Host 代理后的 `/api/v1/logs` 是否返回相同 `supported`/`sites`；
   - 目录 `build_id`/`artifact_sha256` 与当前设备/索引一致；不一致时按 §5 停止。

7. **控制权/写入。** 在 Host 网页或 VS Code 选中远程设备，先添加 Watch/临时监看
   确认只读数据，再申请本车控制权（`control` 按钮；当前远端控制权有效期 30 秒；
   控制权由 Edge 发放）。写入专用测试量并读回；`writes` 中应有 `state="verified"`，
   需要时再有 `flash="saved"`（仅当握手 `param_flash=true`）。远端写入要求当前会话、
   活动索引和选中的设备都一致；会话切换后旧控制令牌失效。不要写业务变量；结果未知
   时只重新读回，不自动重发。

### 7.2 实时数据、日志和失败定位

1. 先有采样需求再判断数据：在 Host 网页或 VS Code 选中远程设备，添加 `test`、
   `a` 或 `test_instance.x` 临时监看，确认数值刷新。没有 Watch、波形或录制需求时
   设备空闲是正常的。
2. 观察远程设备 `counters`：`udp_packets` 应增长，`udp_gaps` 不应持续增加；
   `/api/v1/latest` 的数值/时间应更新。`udp_packets` 不增长且 MCU 在线时，先查 PC
   防火墙/UDP 回程，再怀疑 MCU；`online=true` 只证明 HTTPS 控制和握手状态。
3. 远程日志：确认 Edge 日志 `supported=true`、`sites` 非空，再在 Host 或 VS Code
   订阅同一调用点。临时订阅只验证自己的窗口；跨端同步需使用同一共享方案并加入
   持久订阅，同时排除各自的显示过滤。不要只看 VS Code 菜单能否点击。
4. 写入读回后，再验证断线恢复和独立性：停 Host 后 B 页面仍能工作；停 Edge Wi-Fi
   后观察重连；恢复后核对 `session_id`、索引和控制权是否按预期重新建立。当前远端
   LOG 真机转发、能力透传和 VS Code 置灰仍属待验证/后续项，不要当作已验收。

## 8. 验收记录表

建议把下面每项的实际输出/截图留在本地验证记录中；**不要填未执行的值**。文档中的
命令路径按本次实际产物和配置替换。

| 项目 | 命令或入口 | 预期证据 |
| --- | --- | --- |
| 打包白名单 | `deploy/linux/package-edge.ps1` | 脚本退出 0；wheel 含 7 个 web 资源、无 `_local`/证书/sqlite/mcap/cache；tar 条目与白名单一致 |
| 安装 | `pip show smartcar-debug`、web 资源检查 | 版本为本次 `<VER>`；安装包有 7 个 web 资源（含标注脚本/样式）；check 通过 |
| Edge 服务 | `systemctl status smartcar-debug`、`journalctl` | active (running)，无持续串口打开失败；进程在线只证明这一项 |
| 预检 | §4 服务账户 `Settings.load` 脚本 | 输出 `PREFLIGHT OK`；占位值、目录、串口、证书、IP、配对哈希均通过 |
| Edge 身份 | `GET /api/v1/health` | mode=edge，edge_id=car-01，demo=false，mcu_handshake=v2-direct |
| HTTPS 配对 | 带 token 的 health 或页面“验证配对” | `paired=true` / “已配对”；匿名 health 的 paired 不作为依据 |
| 三来源身份 | §5 命令 | 退出 0，`MATCH`；AXF SHA-256 == 日志 JSON `artifact_sha256`；日志 `build_id` == 握手；online 唯一 |
| MCU 握手/能力 | `GET /api/v1/devices` | online=true，protocol=2；min_period/slots/param_flash/image 为本次实际值 |
| 索引绑定 | `devices[].active_index`、`/api/v1/indexes`、`health.parses` | 当前 AXF 匹配；C 索引同步不增加 Edge parse；重复导入同一 AXF 增量为 0 |
| B 路径 | `https://<EDGE_IP>:8765/` | 配对后可读变量、写测试量并读回；日志页另填 token 后 `sites` 非空 |
| C 路径 | Host `/api/v1/devices` | source=remote，online=true；与 Edge 的 build_id/active_index 一致 |
| 实时样本 | Host `/api/v1/latest`、远程 `counters` | 添加采样需求后数值/`udp_packets` 增长，`udp_gaps` 不明显增长 |
| 远程日志 | Host `/api/v1/logs`、VS Code MCU 日志 | supported=true，sites 非空，records 有内容；真机转发另行记录 |
| 远程写入 | Host 网页写专用测试量 | state=verified；仅在支持且勾选时核对 flash=saved |
| 独立运行 | 停 Host 后访问 Edge B 页面 | Edge 继续服务，不依赖 PC |

目标指标（32 路 1 kHz 连续 60 秒 60000 组、同步 P95、掉电恢复、长时间无人值守等）
需要单独压力和真机验收，不在首次连通性检查里冒充通过。记录时区分“已实现”
“编译通过”“自动化/模拟通过”“真机通过”“待硬件”。

## 9. 常见故障

| 现象 | 优先检查 |
| --- | --- |
| Host 报“无法连接车端 HTTPS 服务”或 TLS 校验失败 | Host 是否用包含 `remote_ca` 的配置启动；旧 Host 是否还占着端口导致新配置未生效；`ca.crt` 路径；Edge 证书 SAN 是否包含所用 IP/DNS；是否用实际 LAN 地址访问；Edge 是否真的监听并启用 HTTPS |
| `curl.exe` 证书错误 / 浏览器警告 | 客户端是否信任正确的 `ca.crt`；Edge 证书是否由同一 CA 签发且 SAN 含实际访问地址；系统时钟是否准确；不要把 `ca.key` 或服务器私钥当信任证书安装 |
| 配对失败 / 403 | 输入的是原始 `<TOKEN>` 还是 `<TOKEN_HASH>`；`[pairing]` 中保存的是 SHA-256（64 位小写）；是否使用 `https://`；客户端名是否对应；日志页是否另填了本客户端 token；Host 的 token 是否先确认 `paired=true` |
| “仅允许连接专用局域网 Edge” | Host 填的是公网/非私网地址，或 `<EDGE_IP>` 解析结果不对；只允许专用网段 |
| 设备离线 / 串口打不开 | `ls -l /dev/serial/by-id/`；配置路径是否解析到网关能枚举的设备；`id smartcar` 是否含 `dialout`；PC/前台进程是否占用串口；`journalctl` 的打开失败；`fuser -v` 占用 |
| 服务起不来 | `journalctl -u smartcar-debug`；Python 版本是否 ≥3.11；venv/依赖是否安装；TOML 语法；证书/私钥/目录权限；端口是否被占用 |
| 浏览器打不开 Edge | Edge 是否监听 `<EDGE_IP>:8765`；ufw；PC 与香橙派是否同网段；`listen` 是否还是 `127.0.0.1`；改 listen 后是否用新地址访问 |
| `systemctl active` 但无设备 | 串口路径/权限/占用；`stop_managed_serial` 是否被“断开”设置；`journalctl`；`/api/v1/ports` 仅本机可用，远端不能枚举端口 |
| devices 有多个在线目标 | 换转接器/换板后旧条目与新设备可能同时在列表；Edge 当前要求一个在线目标；不要按其中任意一个地址写入，先分清当前设备与历史记录 |
| C 路径显示在线但 Watch 不刷新 | 是否已有采样需求；PC 防火墙是否放行 Edge 回发 UDP；`counters.udp_packets` 是否增长；`/api/v1/latest` 是否更新；Edge 与 PC 是否在同一可路由局域网 |
| HTTP/HTTPS 能通但无 UDP 样本 | 同上；HTTPS 控制通路正常不等于 UDP 回程通；检查 Windows 防火墙/AP 隔离/VLAN |
| LOG `supported=false` | 当前板上固件未以 `AGENT_ENABLE_LOG=1` 构建或未烧录该构建；以握手/接口为准，不要按旧构建判断 |
| LOG `supported=true` 但 `sites=[]` | 尚未导入当前 AXF 配套日志目录；JSON `build_id`/`artifact_sha256` 是否匹配；导入是否在 Edge 日志页另行填了 token |
| 索引/日志不匹配 | 用 §5 打三来源；不要拿旧构建或旧 JSON；重编后若同 `build_id` 但 artifact 不同，停止并报告，不要清库或绕过 SQLite 保护 |
| 编译成功但同 ID 下变量数/地址不对（如 7117 变量、`0x200005C4`、含 `build_id_layout_probe`） | 多半是增量构建、源码恢复 mtime 倒退未重编旧 `.o`；停止烧录/绑定，用 `build.ps1`（固定传 `--target all -r`）或删除 `E18/tmp` 全量重建，再核对 6861 变量、`test_instance.x=0x200001C4`、AXF `c13d19ff…`、digest `43d6cb3f…` |
| “同一固件标识已对应另一份索引” | 自动构建 ID 下仍可能因增量恢复 mtime 倒退、或未纳入指纹的第三方源码/工具链变化触发；“固定常量”旧方案也会触发。停止绑定，保留数据，按 §0.1 报告，不要删除数据库；需烧录时先全量 `-r` 重建并复核四元组 |
| 新配置没有生效 | `__main__.py` 会复用同端口兼容 Host；先停旧 Host，或换端口/数据目录；核对 `health.instance_id` 和进程命令行是否带 `--config` |
| 远程设备离线、Edge 仍在线 | 检查 Edge `journalctl`、远程会话是否变化（串口重插会换 session）、Host 重启后连接、网络和 CA 是否仍有效 |
| 打包脚本失败 | `python`/`-Python` 路径；Python 是否 ≥3.11 且已装 `setuptools>=64`；输出已存在时是否需 `-Overwrite`；tar.exe 是否存在；查看脚本报错，不要手工删改白名单 |
| 日志页配对/写入被拒 | 当前日志页是独立密钥框，需再填一次；检查是否已配对到正确 Edge 和客户端；不要和主页面 token 混用 |

## 10. 回退和收尾

1. 先停 Host 或断开远程连接，再停 Edge 服务，避免 Edge 仍占着串口：

   ```bash
   sudo systemctl stop smartcar-debug
   ```

2. 需要撤掉自启动时：`sudo systemctl disable smartcar-debug`。
3. 需要撤销某个客户端的配对密钥：备份 `edge.toml` 后从 `[pairing]` 删除对应行，
   重启 Edge；旧 token 立即失效。不要直接删 `edge_id` 或数据目录。
4. 需要换回本地调试：先停 Edge，再拔 USB 线接回 PC，启动 Host，重新连接 COM 口
   （以实际枚举为准）。
5. 回退安装版本：停止服务，备份当前配置、单元、venv 和数据目录；改回上一版 wheel
   （或恢复 venv 备份），重新核对 `pip show`、web 资源和 §4 预检，再启动。不要删除
   数据目录或原库来“修复”问题；硬件/固件回退按交接文档和原镜像恢复流程执行。
6. 需要彻底卸载：停用并删除 systemd 单元，删除 `/opt/smartcar-debug`、
   `/etc/smartcar-debug`；`/var/lib/smartcar-debug` 含索引、数据库和录制，确认无需
   保留后再归档或删除。**卸载前先备份，不要误删其他服务的文件。**
7. 重签证书时保留原 CA 或重新给 PC/手机安装新 `ca.crt`；只替换服务器证书而不同步
   CA 会导致 Host 校验失败。`ca.key` 始终只在受控 PC 的仓库外位置保管。

## 11. 当前尚未完成、不要在验收中混为一谈

- 发布时本文和打包脚本只完成了**本机文档、构建和文件级校验**；**发布后** OrangePi 已安装
  v1.0.0 + hotfix，真机 `annotations` HTTP 已验证、真实 RAM 写入 + Flash 保存已记录；但复位恢复
  与长录仍在进行、尚未最终验收。其余真机项（性能、长录、断电恢复、多客户端等）仍按 §8 另行留证，
  最终真机结论以 lead 汇总为准。
- 设备快照的 `CAPS/CAPS_EXT` 能力统一发布、`transport`/`capabilities`/`index_state`/
  `last_sample_age_ms` 等字段、VS Code/Web 菜单预置灰；
- 固件身份：自动构建 ID（29 个受管输入的构建前指纹）已于 2026-12-15 实现并本地
  验证；仍待完善：第三方源码/工具链纳入指纹、烧录前 `-r` 全量重建与构建日志门禁的
  自动断言、`GenerateLogIndex` 失败/绕过路径的端到端验证、真实 IDE 按钮与板上运行
  验证、当前板端 `a7f996…/a046…` 的现场只读握手确认；
- 日志页统一同源会话，切车清空旧凭据；
- 插件网关配置路径、Host 实例/版本/CA 加载状态展示、禁止误杀其他服务；
- 远端能力透传和远端 LOG 真机转发（当前仅代码级存在代理路径）；
- 香橙派真实冷启动、Wi-Fi 断连、手机/触摸屏、多客户端同步、长时间录制；
- M2/M5 的 32 路 1 kHz 连续 60 秒、Flash 掉电恢复、VOFA+ GUI 等专项验收；
- 匿名读取收紧（详细索引、录制等按团队策略限制为已配对）尚未实施。

先把本文的打包、预检、连通性、三来源身份、索引、日志、读回和远程写入做扎实，
再进入上述专项验收。
