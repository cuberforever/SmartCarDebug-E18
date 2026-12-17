from dataclasses import dataclass, field
import math
from pathlib import Path
import tomllib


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

    def __post_init__(self):
        if self.mode not in {"host", "edge"}:
            raise ValueError("无效的网关角色")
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
