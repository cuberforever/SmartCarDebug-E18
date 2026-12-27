from dataclasses import dataclass, field
import math
from pathlib import Path
import os
import tomllib

from .target import RT1064, SerialTarget
from .annotation_model import ModelSettings


_RETENTION_TABLE_KEYS = {
    # Short keys are the recommended spelling inside [retention]; the full
    # flat Settings names are accepted as aliases too.
    "enabled": "retention_enabled",
    "retention_enabled": "retention_enabled",
    "keep_recent_sessions": "keep_recent_sessions",
    "interval_seconds": "retention_interval_seconds",
    "retention_interval_seconds": "retention_interval_seconds",
    "trigger_ratio": "retention_trigger_ratio",
    "retention_trigger_ratio": "retention_trigger_ratio",
    "target_ratio": "retention_target_ratio",
    "retention_target_ratio": "retention_target_ratio",
    "min_free_bytes": "retention_min_free_bytes",
    "retention_min_free_bytes": "retention_min_free_bytes",
    "archive_required": "archive_required",
}


@dataclass(frozen=True)
class SpiBus:
    """One fixed Linux controller and chip select, set only by deployment."""
    bus: int
    device: int
    speed_hz: int = 4_000_000
    poll_us: int = 1000
    mode: int = 0

    def __post_init__(self):
        for name, lo, hi in (("bus", 0, 255), ("device", 0, 255),
                             ("speed_hz", 50_000, 100_000_000), ("poll_us", 0, 50_000),
                             ("mode", 0, 3)):
            value = getattr(self, name)
            if type(value) is not int or not lo <= value <= hi:
                raise ValueError(f"spi.{name} 必须是 {lo}–{hi} 范围内的整数")

    @property
    def path(self):
        return f"/dev/spidev{self.bus}.{self.device}"

    @classmethod
    def from_config(cls, table):
        if (not isinstance(table, dict) or not {"bus", "device"} <= table.keys()
                or table.keys() - {"bus", "device", "speed_hz", "poll_us", "mode"}):
            raise ValueError("[spi] 需要 bus 和 device，可选 speed_hz、poll_us、mode")
        return cls(**table)


@dataclass(frozen=True)
class Settings:
    mode: str = "host"
    listen: str = "127.0.0.1"
    port: int = 8765
    data_dir: Path = Path(".smartcar")
    name: str = "SmartCar"
    edge_id: str = ""
    demo: bool = False
    serial_port: str = ""
    baud: int = 115200
    tls_cert: str = ""
    tls_key: str = ""
    client_ttl: float = 6.0
    pairing: dict[str, str] = field(default_factory=dict)
    remote_ca: str = ""
    # Optional raw pairing token for joining a remote Edge from a Host.
    # Kept in the Host config so the UI only needs the OrangePi address.
    edge_token: str = ""
    record_auto: dict[str, int] = field(default_factory=dict)
    record_min_free: int = 1024 * 1024 * 1024
    record_quota: int = 16 * 1024 * 1024 * 1024
    record_segment_seconds: int = 60
    record_segment_bytes: int = 128 * 1024 * 1024
    # Automatic retention.  Defaults are deliberately conservative: only old
    # completed sessions are removed, and only after the recording quota is
    # 80 % full or the minimum free space is crossed.  archive_required=False
    # means old unarchived sessions may be deleted; set it to true when a PC
    # archive confirmation exists.
    retention_enabled: bool = True
    keep_recent_sessions: int = 10
    retention_interval_seconds: float = 300
    retention_target_ratio: float = 0.70
    retention_trigger_ratio: float = 0.80
    retention_min_free_bytes: int = 4 * 1024 * 1024 * 1024
    archive_required: bool = False
    watch_elf: str = ""
    config_path: str = ""
    # Exactly one managed transport per Edge. A native application exports
    # registered variables over a local socket, never process memory addresses.
    local_socket: str = ""
    serial_target: SerialTarget = RT1064
    trigger_enabled: bool = False
    trigger_actions: dict[str, str] = field(default_factory=lambda: {"1": "发车"})
    annotation_ai: ModelSettings | None = None
    edge_web: str = "panel"
    two_devices: bool = False
    panel_target: str = "auto"
    serial_transport: str = "usb_cdc"
    spi: SpiBus | None = None

    @property
    def mcu_transport(self):
        return "spi" if self.spi else self.serial_transport

    @property
    def display_target(self):
        if self.panel_target != "auto":
            return self.panel_target
        return "linux" if self.local_socket else "mcu"

    @property
    def web_ui(self):
        return self.edge_web if self.mode == "edge" else "full"

    @property
    def managed_device(self) -> bool:
        return self.mode == "edge" and not self.demo and bool(self.serial_port or self.spi or self.local_socket)

    def __post_init__(self):
        if self.annotation_ai is None:
            # A board may inherit the same login environment as development
            # tools. Only the computer Host consumes cloud configuration.
            model = ModelSettings.from_env() if self.mode == "host" else ModelSettings()
            object.__setattr__(self, "annotation_ai", model)
        if self.edge_web not in ("panel", "off", "full"):
            raise ValueError("edge_web 应为 panel、off 或 full")
        if type(self.two_devices) is not bool or self.panel_target not in ("auto", "linux", "mcu"):
            raise ValueError("two_devices 需要布尔值，panel_target 应为 auto、linux 或 mcu")
        if self.serial_transport not in ("usb_cdc", "uart"):
            raise ValueError("serial_transport 只支持 usb_cdc 或 uart。Linux SPI 请使用 [spi]")
        if not isinstance(self.serial_port, str) or type(self.baud) is not int:
            raise ValueError("serial_port 必须是字符串，baud 必须是整数")
        if self.spi is not None:
            if not isinstance(self.spi, SpiBus):
                raise ValueError("spi 需要有效的 [spi] 配置")
            if self.mode != "edge" or self.demo or self.serial_port or self.serial_transport != "usb_cdc":
                raise ValueError("[spi] 仅供非演示 Linux Edge 使用，不能同时指定串口")
        if self.two_devices:
            if (self.mode != "edge" or self.demo or not (self.serial_port or self.spi) or not self.local_socket
                    or not isinstance(self.edge_id, str) or not 1 <= len(self.edge_id.strip()) <= 112):
                raise ValueError("双设备 Edge 需要稳定的 edge_id、独立的 MCU 连接（serial_port 或 [spi]）和 local_socket")
        elif self.panel_target != "auto" and self.panel_target != ("linux" if self.local_socket else "mcu"):
            raise ValueError("panel_target 必须指向本机已配置的设备")
        if not isinstance(self.annotation_ai, ModelSettings):
            raise ValueError("annotation_ai 需要有效的模型配置")
        if self.mode == "edge" and self.annotation_ai.enabled:
            raise ValueError("请在电脑 Host 的 [annotation_ai] 配置云端标注，Edge 仅保存标注结果")
        if self.mode not in {"host", "edge"}:
            raise ValueError("无效的网关角色")
        if not isinstance(self.local_socket, str):
            raise ValueError("local_socket 必须是 Unix socket 绝对路径")
        if not isinstance(self.serial_target, SerialTarget):
            raise ValueError("serial_target 需要有效的目标内存配置")
        if self.local_socket:
            if self.mode != "edge" or self.demo or (self.serial_port or self.spi) and not self.two_devices:
                raise ValueError("local_socket 只适用于非演示 Edge，单设备模式不能同时配置 serial_port 或 [spi]")
            if (not self.local_socket.startswith("/") or "\0" in self.local_socket
                    or len(self.local_socket.encode("utf-8")) > 107):
                raise ValueError("local_socket 需要不超过 107 字节的 Unix 绝对路径")
        if type(self.trigger_enabled) is not bool:
            raise ValueError("trigger_enabled 必须是布尔值")
        if not isinstance(self.trigger_actions, dict) or not 1 <= len(self.trigger_actions) <= 16:
            raise ValueError("trigger_actions 必须为 1 至 16 个指令的表")
        for key, label in self.trigger_actions.items():
            if (not isinstance(key, str) or not key.isascii() or not key.isdecimal()
                    or key.startswith("0") or len(key) > 3 or int(key) > 255
                    or not isinstance(label, str) or not 1 <= len(label.strip()) <= 32
                    or not label.isprintable()):
                raise ValueError("trigger_actions 需要 1 至 255 的指令编号和 1 至 32 个可显示字符的名称")
        if self.mode == "host" and self.listen not in {"127.0.0.1", "::1"}:
            raise ValueError("Host 只能监听回环地址")
        if (not self.demo and self.mode == "edge" and self.listen not in {"127.0.0.1", "::1"}
                and not self.edge_id):
            raise ValueError("局域网 Edge 需要配置稳定的 edge_id")
        if bool(self.tls_cert) != bool(self.tls_key):
            raise ValueError("TLS 证书和私钥需要同时配置")
        if not isinstance(self.retention_enabled, bool):
            raise ValueError("retention_enabled 必须是布尔值")
        if not isinstance(self.archive_required, bool):
            raise ValueError("archive_required 必须是布尔值")
        if (isinstance(self.keep_recent_sessions, bool)
                or not isinstance(self.keep_recent_sessions, int)
                or self.keep_recent_sessions < 0):
            raise ValueError("keep_recent_sessions 必须是非负整数")
        if (isinstance(self.retention_interval_seconds, bool)
                or not isinstance(self.retention_interval_seconds, (int, float))
                or not math.isfinite(float(self.retention_interval_seconds))
                or float(self.retention_interval_seconds) <= 0):
            raise ValueError("retention_interval_seconds 必须是正数")
        for name in ("retention_target_ratio", "retention_trigger_ratio"):
            value = getattr(self, name)
            if (isinstance(value, bool) or not isinstance(value, (int, float))
                    or not math.isfinite(float(value)) or not 0 < float(value) <= 1):
                raise ValueError(f"{name} 必须在 (0, 1] 内")
        if self.retention_target_ratio > self.retention_trigger_ratio:
            raise ValueError("retention_target_ratio 不能大于 retention_trigger_ratio")
        if (isinstance(self.retention_min_free_bytes, bool)
                or not isinstance(self.retention_min_free_bytes, int)
                or self.retention_min_free_bytes < 0):
            raise ValueError("retention_min_free_bytes 必须是非负整数")

    @classmethod
    def load(cls, path, **overrides):
        config = {}
        if path:
            with Path(path).open("rb") as stream:
                config = tomllib.load(stream)
            if "spi" in config:
                if "serial_transport" in config or "baud" in config:
                    raise ValueError("[spi] 不能同时指定 serial_transport 或 baud")
                config["spi"] = SpiBus.from_config(config["spi"])
            if "annotation_ai" in config:
                config["annotation_ai"] = ModelSettings.from_config(config["annotation_ai"])
            if "serial_target" in config:
                if "SMARTCAR_PORT_PROFILE" in os.environ:
                    raise ValueError("请在 SMARTCAR_PORT_PROFILE 与 [serial_target] 中只指定一种芯片配置")
                if config.get("local_socket") and not config.get("two_devices"):
                    raise ValueError("同机模式不使用 serial_target，变量由车控程序注册")
                config["serial_target"] = SerialTarget.from_config(config["serial_target"])
            table = config.pop("retention", None)
            if table is not None:
                if not isinstance(table, dict):
                    raise ValueError("[retention] 必须是 TOML 表")
                unknown = sorted(set(table) - set(_RETENTION_TABLE_KEYS))
                if unknown:
                    raise ValueError("未知的 [retention] 配置项：" + "、".join(unknown))
                for key, value in table.items():
                    flat = _RETENTION_TABLE_KEYS[key]
                    if flat in config:
                        raise ValueError(
                            f"配置项重复：{flat} 同时出现在顶层与 [retention].{key}")
                    config[flat] = value
            config["config_path"] = str(Path(path).resolve())
        config.update({name: value for name, value in overrides.items() if value is not None})
        config["data_dir"] = Path(config.get("data_dir", Path.home() / ".smartcar-debug" / config.get("mode", "host")))
        return cls(**config)
