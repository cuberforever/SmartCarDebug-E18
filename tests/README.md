# 上位机回归测试

当前仓库内的 P0 回归使用标准库 `unittest` 和 FastAPI `TestClient`，不需要真实
串口或香橙派。测试读取当前 `E18/out/E18/e18_freertos_debug/E18.axf`，覆盖：

- 配置预检：Host/Edge、监听、数据目录、TLS/CA、配对哈希、串口占位值；
- `--check-config` JSON 输出；
- 本机 A 路径 Host 解析 AXF；
- Edge 未配对/错误密钥/跨源拒绝、配对导入与重复导入复用解析；
- 可移植索引导入不触发 Edge 解析（C 路径的索引同步部分）；
- health 的实例/版本/配置/CA/托管状态字段；
- Edge 托管串口失败状态与 `managed/recover`。

运行（从仓库根目录，使用装有 fastapi/httpx/pyserial/pyelftools 的 Python 3.11+）：

```powershell
$env:PYTHONWARNINGS = "ignore"
python -m unittest tests.test_p0_gateway -v
```

当前 Python 环境没有 `pytest`，测试只依赖 `unittest`。测试以临时目录隔离数据库，
不修改用户 Host 数据目录；`E18.axf` 缺失时相关测试会跳过。香橙派到位后的真实
B/C 远程会话、TLS 和 UDP 仍属于 R1 验收，不由这些测试代替。
