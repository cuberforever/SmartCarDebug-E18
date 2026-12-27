"""Read-only configuration and deployment preflight checks."""

from __future__ import annotations

import ipaddress
import importlib.util
import sys
import os
from pathlib import Path
import re
import socket
import stat

from . import __version__
from .settings import Settings

PAIRING_HASH = re.compile(r"[0-9a-f]{64}")
LOOPBACK = {"127.0.0.1", "::1", "localhost"}


def _nearest_writable(path: Path) -> tuple[bool, Path]:
    """Find the nearest existing ancestor and check whether it is writable."""
    current = path
    while not current.exists():
        if current.parent == current:
            return False, current
        current = current.parent
    return os.access(current, os.W_OK), current


def _serial_device_present(path: str) -> bool:
    if os.name == "nt" or path.upper().startswith("COM"):
        from serial.tools import list_ports

        return any(item.device.lower() == path.lower() for item in list_ports.comports())
    return Path(path).exists()


def _serial_group_warning(path: str) -> str | None:
    if os.name == "nt":
        return None
    try:
        import grp
    except ImportError:
        return None
    try:
        info = Path(path).stat()
        if not stat.S_ISCHR(info.st_mode):
            return None
        if os.geteuid() == 0:
            return None
        group = grp.getgrgid(info.st_gid).gr_name
        if info.st_gid not in os.getgroups() and group not in os.environ.get("GROUPS", "").split():
            return f"设备所属组为 {group}，当前账户不在该组；服务需要 SupplementaryGroups={group}"
    except (OSError, KeyError):
        return None
    return None


def check_settings(settings: Settings) -> dict:
    """Return human- and machine-readable preflight results.

    The check never opens a serial port, creates data directories or starts a
    server.  A missing device path is a warning because the managed Edge loop
    retries it; placeholders and unreadable TLS/CA files are errors.
    """
    checks: list[dict] = []
    errors: list[str] = []
    warnings: list[str] = []

    def add(name: str, status: str, detail: str):
        checks.append({"name": name, "status": status, "detail": detail})
        if status == "error":
            errors.append(f"{name}: {detail}")
        elif status == "warn":
            warnings.append(f"{name}: {detail}")

    if not 1 <= settings.port <= 65535:
        add("port", "error", f"端口 {settings.port} 不在 1–65535 范围内")
    else:
        add("port", "ok", f"{settings.listen}:{settings.port}")

    if not 1200 <= settings.baud <= 4_000_000:
        add("baud", "error", f"波特率 {settings.baud} 不受支持")

    if settings.web_ui == "panel":
        host = "[::1]" if settings.listen in {"::", "::1"} else "127.0.0.1"
        scheme = "https" if settings.tls_cert else "http"
        extra = "，请确认证书 SAN 包含回环地址且触屏信任签发 CA" if settings.tls_cert else ""
        add("web_ui", "info", f"仅本机操作面板 {scheme}://{host}:{settings.port}/{extra}")
    else:
        add("web_ui", "info", "网页已关闭，仅提供网关接口" if settings.web_ui == "off" else "完整调试工作台")

    model = settings.annotation_ai
    if settings.mode == "edge":
        add("annotation_ai", "info", "模型密钥和生成任务由电脑 Host 管理")
    elif model.enabled:
        reason = model.unavailable()
        detail = f"{model.endpoint_host}，模型 {model.model}，每批 {model.batch_size} 项，"
        detail += "可按次附源码" if model.allow_source else "不发送源码"
        add("annotation_ai", "warn" if reason else "ok", reason or detail)
    else:
        add("annotation_ai", "info", "未启用云端标注，手工标注和本地规则仍可使用")

    data = Path(settings.data_dir)
    if data.exists():
        if data.is_dir() and os.access(data, os.W_OK):
            add("data_dir", "ok", f"{data} 可写")
        else:
            add("data_dir", "error", f"{data} 不是可写目录")
    else:
        writable, ancestor = _nearest_writable(data)
        if writable:
            add("data_dir", "warn", f"{data} 尚未创建；最近可写父目录为 {ancestor}")
        else:
            add("data_dir", "error", f"{data} 无法创建，父目录不可写")

    if settings.mode == "host":
        if settings.listen not in LOOPBACK:
            add("listen", "error", "Host 只允许监听回环地址")
        else:
            add("listen", "ok", f"Host 回环监听 {settings.listen}")
        if settings.remote_ca:
            ca = Path(settings.remote_ca)
            if ca.is_file() and os.access(ca, os.R_OK):
                add("remote_ca", "ok", f"已加载远端 CA：{ca}")
            else:
                add("remote_ca", "error", f"remote_ca 不存在或不可读：{ca}")
        else:
            add("remote_ca", "info", "未配置 remote_ca；连接自签/私有 CA 的 Edge 时会校验失败")
    elif settings.mode == "edge":
        if settings.demo:
            add("demo", "info", "演示模式：跳过串口、TLS 和配对检查")
        if settings.edge_id:
            add("edge_id", "ok", settings.edge_id)
        elif settings.demo or settings.listen in LOOPBACK:
            add("edge_id", "warn", "Edge 未配置 edge_id；本地演示可用，但网络部署必须固定")
        else:
            add("edge_id", "error", "局域网 Edge 必须配置稳定的 edge_id")

        if settings.listen in LOOPBACK:
            add("listen", "warn", f"Edge 仅监听回环 {settings.listen}；PC/手机无法从局域网访问")
        else:
            try:
                ip = ipaddress.ip_address(settings.listen)
            except ValueError:
                add("listen", "error", f"监听地址不是 IP：{settings.listen}")
            else:
                if ip.is_unspecified:
                    add("listen", "warn", "监听 0.0.0.0/:: 会暴露所有接口；建议填写明确的 LAN 地址")
                else:
                    family = socket.AF_INET6 if ip.version == 6 else socket.AF_INET
                    try:
                        with socket.socket(family, socket.SOCK_STREAM) as probe:
                            probe.bind((settings.listen, 0))
                    except OSError:
                        add("listen", "error", f"监听地址 {settings.listen} 不是本机已分配的地址")
                    else:
                        add("listen", "ok", f"本机已分配监听地址 {settings.listen}")

        if settings.tls_cert and settings.tls_key:
            missing = [label for label, path in (("tls_cert", settings.tls_cert), ("tls_key", settings.tls_key))
                       if not (Path(path).is_file() and os.access(path, os.R_OK))]
            if missing:
                add("tls", "error", f"证书/私钥不可读：{', '.join(missing)}")
            else:
                add("tls", "ok", "HTTPS 证书和私钥可读")
        elif not settings.demo:
            add("tls", "warn", "未配置 HTTPS；只有本机回环可编辑，远端上传/写入/日志配对不可用")

        invalid = [name for name, value in settings.pairing.items()
                   if not isinstance(name, str) or not name or not isinstance(value, str)
                   or not PAIRING_HASH.fullmatch(value)]
        if invalid:
            add("pairing", "error", f"配对哈希必须是 64 位小写十六进制：{', '.join(map(str, invalid))}")
        elif settings.pairing:
            add("pairing", "ok", f"已配置 {len(settings.pairing)} 个配对客户端（只存 SHA-256）")
        elif not settings.demo:
            add("pairing", "warn", "未配置 [pairing]；远端写入、索引上传和远程日志不可用")

        if settings.local_socket:
            endpoint = Path(settings.local_socket)
            if not hasattr(socket, "AF_UNIX") or not hasattr(socket, "SO_PEERCRED"):
                add("local_socket", "error", "同机车控程序需要 Linux Unix socket 和 SO_PEERCRED")
            elif not endpoint.exists():
                add("local_socket", "warn", "等待车控程序创建本地 socket，Edge 将自动重连")
            elif not endpoint.is_socket():
                add("local_socket", "error", "local_socket 必须指向 Unix socket")
            elif endpoint.stat().st_uid != os.geteuid():
                add("local_socket", "error", "车控程序与 Edge 应使用同一 Linux 账户")
            elif (endpoint.parent.stat().st_uid != os.geteuid()
                  or endpoint.parent.stat().st_mode & 0o077 or endpoint.stat().st_mode & 0o077):
                add("local_socket", "error", "请使用本账户的私有目录 (0700) 和 socket (0600)")
            elif not os.access(endpoint, os.W_OK):
                add("local_socket", "error", "当前服务账户无法连接 Unix socket")
            else:
                add("local_socket", "ok", "已找到同机车控程序的 socket")
        if settings.spi:
            bus = settings.spi
            device = Path(bus.path)
            if not sys.platform.startswith("linux"):
                add("spi", "error", "SPI 主机需要 Linux Edge 和 spidev")
            else:
                if importlib.util.find_spec("spidev") is None:
                    add("spi_driver", "error", "请在网关 Python 环境安装 spidev 或 smartcar-debug[spi]")
                if device.is_symlink() or (device.exists() and not device.is_char_device()):
                    add("spi_device", "error", f"{device} 必须是 spidev 字符设备")
                elif not device.exists():
                    add("spi_device", "warn", f"未找到 {device}，请检查板级设备树和 spidev 驱动")
                elif not os.access(device, os.R_OK | os.W_OK):
                    add("spi_access", "error", f"当前账户没有 {device} 的读写权限")
                else:
                    add("spi_device", "ok", f"{device} · 模式 {bus.mode} · {bus.speed_hz} Hz · 间隔 {bus.poll_us} µs")
        elif not settings.demo and (not settings.local_socket or settings.two_devices):
            if settings.serial_transport == "uart":
                add("uart", "info", f"UART {settings.baud} 8N1，周期采样预算 {settings.baud * 3 // 40} B/s")
            serial_port = settings.serial_port
            if not serial_port:
                add("serial_port", "error", "Edge 未配置 serial_port")
            elif "REPLACE" in serial_port.upper() or "CHANGE_ME" in serial_port.upper():
                add("serial_port", "error", f"serial_port 仍是占位值：{serial_port}")
            elif not _serial_device_present(serial_port):
                add("serial_port", "warn", f"当前未枚举到 {serial_port}；Edge 启动后会按退避策略重试")
            elif os.name == "posix" and not serial_port.upper().startswith("COM") and not Path(serial_port).is_char_device():
                add("serial_port", "error", f"{serial_port} 不是串口字符设备")
            else:
                add("serial_port", "ok", serial_port)
                if os.name != "nt" and not serial_port.upper().startswith("COM") and not os.access(
                        serial_port, os.R_OK | os.W_OK):
                    add("serial_access", "error", f"当前账户没有 {serial_port} 的读写权限")
                elif os.name != "nt" and not serial_port.upper().startswith("COM"):
                    add("serial_access", "ok", f"当前账户可读写 {serial_port}")
                warning = _serial_group_warning(serial_port)
                if warning:
                    add("serial_group", "warn", warning)

    if settings.trigger_enabled:
        if settings.web_ui == "off":
            add("triggers", "warn", "网页已关闭。如需在本机触屏操作，请设置 edge_web = \"panel\"")
        elif settings.web_ui != "panel" and settings.listen not in LOOPBACK and settings.listen not in {"0.0.0.0", "::"}:
            add("triggers", "warn", "当前监听地址不含回环，车载触屏需要网关本机回环入口")
        else:
            add("triggers", "info", "仅网关本机可在 5 秒内解锁并发送单次触发指令")
    if settings.two_devices:
        add("targets", "info", f"MCU 与 Linux 程序共用一个 Edge，触屏目标固定为 {settings.display_target}")
        extra = data / "linux-device"
        if extra.exists() and (not extra.is_dir() or not os.access(extra, os.W_OK) or extra.is_symlink()):
            add("linux_data", "error", f"{extra} 应是独立可写的 Linux 设备目录")
    ok = not errors
    return {
        "ok": ok,
        "errors": errors,
        "warnings": warnings,
        "checks": checks,
        "mode": settings.mode,
        "config_path": settings.config_path,
        "version": __version__,
    }
