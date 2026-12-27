"""SPI 槽编解码、Linux spidev 驱动及旧的单次事务原型。

正式网关由 spi_device.SpiAgentTransport 复用本文件的槽格式和驱动。
正式协议每次 CS 全双工交换一个 512 字节槽，请求带一条完整的 COBS 帧或为空，
响应可含多条带 00 分隔符的完整 COBS 帧。主机和 MCU 分别计数，不自动重放。
下文的两阶段 SpiTransport 只用于独立实验，不用于连接 MCU 或重试写操作。

旧事务原型设计要点
==================
* SPI 是主机驱动的同步事务总线，不是字节流。一次“请求槽 -> 响应槽”交换
  由两个固定 512 字节的槽位组成，槽格式与 CS 时序分开配置：

  - 默认 ``turnaround_mode="split"``：请求 CS（512B）→ 从机软件周转
    ``turnaround_gap_s``（默认 1ms）→ 响应 CS（512B 全零占位，读出响应槽）。
    这样 RT1064 从机在两条 CS 之间有时间解析请求、算 CRC、准备 TX FIFO /
    DMA，不必在同一个 1024B 连续时钟内实时应答。
  - ``turnaround_mode="single"``：一次 CS 内完成 1024B 全双工（请求槽 +
    512B 全零占位）。要求从机在第二段 512B 时钟开始前已备好响应，默认不用。
* 每个槽位固定 512 字节，含魔数、版本、类型、标志、序号、负载长度前缀和
  CRC-16/CCITT-FALSE。负载内嵌一个去 COBS 的 agent-v2 逻辑帧
  (``<BBHH>`` 头 + 最多 480 字节负载)，因此单帧最长 486 字节，可放入
  500 字节的槽负载容量。
* 复用边界：命令号、负载布局、Frame 校验、ACK 状态语义来自
  ``agent_protocol`` / ``protocol/agent-v2.txt``；COBS 定界、字节流读取、
  设备主动推送不适用于 SPI。SPI 额外提供槽位完整性校验、主机硬超时与重试。
* 只支持“一个请求 -> 一个 v2 应答帧”。从机把应答拆成多个响应槽时，主机用
  显式 CONTINUE 事务按序取回并在槽位层重组（最多 4 个槽），不做字节流拼接。
* 本原型不实现 agent-v2 的 HELLO->ACK+CAPS 双帧引导、GROUP_SAMPLE 主动
  采样、图像、LOG、PERSIST 与 VOFA；详见 docs/SPI传输原型.md。

线程模型：``xfer`` 由内部锁串行化；后端的每次 ``xfer``（一个 CS 相位）在
独立工作线程中执行，以便施加主机硬时限。硬时限触发后传输进入 faulted 状态，必须
``close()`` 后重新 ``open()``。不要在 backend.xfer 内回调 transport 的方法
（会等待当前事务释放锁）。
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
import math
import struct
import threading
import time
from typing import Any, Callable, Iterable, Mapping

from . import agent_protocol as wire


# ---------------------------------------------------------------------------
# 线格式常量（修改任何一项都意味着主机与 MCU 从机需要同步改版）
# ---------------------------------------------------------------------------

SPI_MAGIC = b"SP"
SPI_FRAME_VERSION = 1

SPI_SLOT_SIZE = 512
SPI_SLOT_HEADER_SIZE = 12
SPI_SLOT_PAYLOAD_MAX = SPI_SLOT_SIZE - SPI_SLOT_HEADER_SIZE  # 500 >= 486
SPI_XFER_SIZE = SPI_SLOT_SIZE * 2  # 一次 CS 有效区间的全双工时序长度

SPI_SLOT_REQUEST = 1
SPI_SLOT_RESPONSE = 2
SPI_SLOT_CONTINUE = 3
SPI_SLOT_KINDS = (SPI_SLOT_REQUEST, SPI_SLOT_RESPONSE, SPI_SLOT_CONTINUE)
SPI_FLAG_MORE = 0x01

#: 一个逻辑请求最多允许的响应槽数（含随请求返回的第一片）。
SPI_MAX_RESPONSE_SLOTS = 4

#: 一次事务的 RX 前半（请求回显区）与续传时的占位负载均为主机发出的全零。
SPI_DUMMY_SLOT = bytes(SPI_SLOT_SIZE)

#: split 模式：每条 CS 只承载一个槽（512B）；single 模式：一条 CS 承载 1024B。
SPI_TURNAROUND_MODES = ("split", "single")

# 槽前缀（10 字节）：magic, version, type, flags, reserved, seq, payload_len。
# CRC 紧跟在后面（10..11），再后面是负载（12..）。
_SLOT_PREFIX = struct.Struct("<2sBBBBHH")
_SLOT_CRC = struct.Struct("<H")
_SLOT_PREFIX_SIZE = _SLOT_PREFIX.size  # 10
assert _SLOT_PREFIX_SIZE + _SLOT_CRC.size == SPI_SLOT_HEADER_SIZE


# ---------------------------------------------------------------------------
# CRC16
# ---------------------------------------------------------------------------

def _make_crc16_table() -> tuple[int, ...]:
    table = []
    for byte in range(256):
        crc = byte << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1021) & 0xFFFF if crc & 0x8000 else (crc << 1) & 0xFFFF
        table.append(crc)
    return tuple(table)


_CRC16_TABLE = _make_crc16_table()


def crc16_ccitt_false(data: bytes) -> int:
    """CRC-16/CCITT-FALSE：poly=0x1021, init=0xFFFF, 不反射, xorout=0。

    参考值：``crc16_ccitt_false(b"123456789") == 0x29B1``。
    """
    crc = 0xFFFF
    for value in data:
        crc = ((crc << 8) & 0xFFFF) ^ _CRC16_TABLE[((crc >> 8) ^ value) & 0xFF]
    return crc


# ---------------------------------------------------------------------------
# 异常
# ---------------------------------------------------------------------------

class SpiError(Exception):
    """SPI 回退传输的基类异常。"""

    retryable = False
    counter: str | None = None


class SpiNotReadyError(SpiError):
    """传输未打开、已故障，或后端报告从机未就绪。"""


class SpiBackendError(SpiError):
    """spidev 后端不可用、打开/关闭失败或后端行为异常。"""


class SpiTimeoutError(SpiError):
    """事务超时。

    ``retryable=True`` 表示后端主动报告超时（未留下仍在执行的事务），可以
    重试；``retryable=False`` 表示主机硬时限已触发、后端调用仍阻塞，传输已
    进入 faulted 状态，必须 close()/open()。
    """

    def __init__(self, message: str, *, retryable: bool = True, counter: str | None = "timeouts"):
        super().__init__(message)
        self.retryable = retryable
        self.counter = counter


class SpiIoError(SpiError):
    """SPI 后端 I/O 错误（可重试）。"""

    retryable = True
    counter = "io_errors"


class SpiFramingError(SpiError):
    """槽位/事务成帧错误。``kind`` 为 ``crc``、``short`` 或其他语义标签。"""

    retryable = True
    _COUNTERS = {"crc": "crc_errors", "short": "short_xfers"}

    def __init__(self, message: str, *, kind: str = "bad"):
        super().__init__(message)
        self.kind = kind
        self.counter = self._COUNTERS.get(kind, "bad_frames")


class SpiSequenceError(SpiError):
    """槽序号或内嵌 v2 帧序号与当前请求不一致（可重试，按失步处理）。"""

    retryable = True
    counter = "sequence_errors"


class SpiProtocolError(SpiError, ValueError):
    """主机参数错误或应答不符合命令语义（不可重试）。"""

    counter = "protocol_errors"


class SpiRejected(SpiError, ValueError):
    """设备以 ACK 明确拒绝请求（非 OK 状态，不可重试）。"""

    counter = "rejected"

    def __init__(self, command: int, status: int, message: str | None = None):
        self.command = command
        self.status = status
        self.status_name = wire.STATUS_NAMES.get(status, str(status))
        super().__init__(message or f"设备拒绝命令 {command}（状态 {status}: {self.status_name}）")


class SpiVerifyError(SpiProtocolError):
    """写后读回不一致。传输级两次请求都已成功，单独计入 verify_errors。"""

    counter = "verify_errors"


# ---------------------------------------------------------------------------
# 槽位编码 / 解码（也是 fake 从机测试可复用的公开辅助接口）
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class SpiSlot:
    """一个已解码的固定 512 字节槽位。"""

    kind: int
    sequence: int
    payload: bytes
    more: bool = False


def _as_bytes(value: Any, name: str) -> bytes:
    if not isinstance(value, (bytes, bytearray, memoryview)):
        raise SpiProtocolError(f"{name} 必须是 bytes/bytearray/memoryview")
    return bytes(value)


def encode_slot(kind: int, sequence: int, payload: bytes = b"", *, more: bool = False) -> bytes:
    """按槽格式编码一个 512 字节槽位（发送方零填充，CRC 覆盖前缀与负载）。"""
    if kind not in SPI_SLOT_KINDS:
        raise SpiProtocolError(f"未知槽类型 {kind!r}")
    if type(sequence) is not int or not 0 <= sequence <= 0xFFFF:
        raise SpiProtocolError("槽序号必须在 0..65535 之间")
    data = _as_bytes(payload, "槽负载")
    if len(data) > SPI_SLOT_PAYLOAD_MAX:
        raise SpiProtocolError(f"槽负载 {len(data)} 字节超过容量 {SPI_SLOT_PAYLOAD_MAX}")
    if more and kind != SPI_SLOT_RESPONSE:
        raise SpiProtocolError("只有 RESPONSE 槽可以设置 MORE 标志")
    flags = SPI_FLAG_MORE if more else 0
    prefix = _SLOT_PREFIX.pack(SPI_MAGIC, SPI_FRAME_VERSION, kind, flags, 0, sequence, len(data))
    crc = crc16_ccitt_false(prefix + data)
    body = prefix + _SLOT_CRC.pack(crc) + data
    return body + bytes(SPI_SLOT_SIZE - len(body))


def decode_slot(
    slot: bytes,
    *,
    expected_kind: int | None = None,
    expected_sequence: int | None = None,
) -> SpiSlot:
    """解码槽位并按固定顺序校验：长度、魔数、版本、类型、标志、保留、长度、CRC、序号。

    发送方填充的尾部字节不参与 CRC，接收方忽略。任一检查失败抛出
    ``SpiFramingError``（带 ``kind`` 与计数器名）或 ``SpiSequenceError``。
    """
    if not isinstance(slot, (bytes, bytearray, memoryview)):
        raise SpiFramingError("槽位不是字节串", kind="short")
    raw = bytes(slot)
    if len(raw) != SPI_SLOT_SIZE:
        raise SpiFramingError(f"槽位长度 {len(raw)}，应为 {SPI_SLOT_SIZE}", kind="short")
    magic, version, kind, flags, reserved, sequence, length = _SLOT_PREFIX.unpack_from(raw, 0)
    if magic != SPI_MAGIC:
        raise SpiFramingError(f"槽魔数 {magic!r} 不是 {SPI_MAGIC!r}", kind="magic")
    if version != SPI_FRAME_VERSION:
        raise SpiFramingError(f"槽版本 {version} 不是 {SPI_FRAME_VERSION}", kind="version")
    if kind not in SPI_SLOT_KINDS:
        raise SpiFramingError(f"未知槽类型 {kind}", kind="type")
    if expected_kind is not None and kind != expected_kind:
        raise SpiFramingError(f"槽类型 {kind} 不是期望的 {expected_kind}", kind="type")
    if flags & ~SPI_FLAG_MORE:
        raise SpiFramingError(f"槽标志含未知位 0x{flags:02x}", kind="flags")
    if flags & SPI_FLAG_MORE and kind != SPI_SLOT_RESPONSE:
        raise SpiFramingError("只有 RESPONSE 槽可以设置 MORE 标志", kind="flags")
    if reserved != 0:
        raise SpiFramingError(f"保留字节必须为 0，实际为 0x{reserved:02x}", kind="reserved")
    if length > SPI_SLOT_PAYLOAD_MAX:
        raise SpiFramingError(f"槽负载长度 {length} 超过容量 {SPI_SLOT_PAYLOAD_MAX}", kind="length")
    payload = raw[SPI_SLOT_HEADER_SIZE:SPI_SLOT_HEADER_SIZE + length]
    stored_crc, = _SLOT_CRC.unpack_from(raw, _SLOT_PREFIX_SIZE)
    actual_crc = crc16_ccitt_false(raw[:_SLOT_PREFIX_SIZE] + payload)
    if actual_crc != stored_crc:
        raise SpiFramingError(
            f"槽 CRC 不匹配（收到 0x{stored_crc:04x}，计算 0x{actual_crc:04x}）", kind="crc"
        )
    if expected_sequence is not None and sequence != expected_sequence:
        raise SpiSequenceError(f"槽序号 {sequence} 与当前请求序号 {expected_sequence} 不一致")
    return SpiSlot(kind=kind, sequence=sequence, payload=payload, more=bool(flags & SPI_FLAG_MORE))


# ---------------------------------------------------------------------------
# 配置与能力降级常量
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class SpiConfig:
    """Linux spidev 配置。

    ``bus``/``device`` 对应 ``/dev/spidev<bus>.<device>``；Linux spidev 没有
    独立的片选参数，``device`` 就是片选号（``chip_select`` 为只读别名）。

    ``turnaround_mode`` 决定一次槽交换使用几条 CS：

    * ``"split"``（默认）：请求槽与响应槽各占一次 512B ``xfer2``（各一条 CS），
      中间由主机休眠 ``turnaround_gap_s`` 秒（默认 0.001s）。从机可在两条 CS
      之间解析请求并准备响应。推荐用于 RT1064 LPSPI 从机。
    * ``"single"``：一次 1024B ``xfer2``（一条 CS），请求槽后紧跟 512B 全零
      占位以时钟出响应槽。从机必须在请求槽接收期间就备好响应；仅当从机
      硬件/DMA 能保证同 CS 实时应答时使用。此时 ``turnaround_gap_s`` 不生效。

    ``timeout_s`` 是**每次后端 xfer（每个 CS 相位）**的主机硬时限，不是整个
    请求的总时限；一次 split 交换最坏等待 2×timeout_s + turnaround_gap_s
    （重试另计）。``retries`` 是整个请求的重试次数（重试会重新发 REQUEST）。
    """

    bus: int = 0
    device: int = 0
    speed_hz: int = 1_000_000
    mode: int = 0
    bits_per_word: int = 8
    timeout_s: float = 0.2
    retries: int = 2
    turnaround_mode: str = "split"
    turnaround_gap_s: float = 0.001

    def __post_init__(self) -> None:
        if type(self.bus) is not int or not 0 <= self.bus <= 255:
            raise ValueError("SPI bus 必须是 0..255 的整数")
        if type(self.device) is not int or not 0 <= self.device <= 255:
            raise ValueError("SPI device（片选号）必须是 0..255 的整数")
        if type(self.speed_hz) is not int or self.speed_hz <= 0:
            raise ValueError("SPI speed_hz 必须是正整数")
        if type(self.mode) is not int or self.mode not in (0, 1, 2, 3):
            raise ValueError("SPI mode 必须是 0..3")
        if type(self.bits_per_word) is not int or self.bits_per_word != 8:
            raise ValueError("本原型的槽格式固定为 8-bit 字长")
        if type(self.timeout_s) not in (int, float) or not math.isfinite(self.timeout_s) or self.timeout_s <= 0:
            raise ValueError("SPI 事务超时必须是有限正数（秒）")
        if type(self.retries) is not int or not 0 <= self.retries <= 10:
            raise ValueError("SPI 重试次数必须是 0..10 的整数")
        if self.turnaround_mode not in SPI_TURNAROUND_MODES:
            raise ValueError("turnaround_mode 必须是 'split' 或 'single'")
        if (
            type(self.turnaround_gap_s) not in (int, float)
            or not math.isfinite(self.turnaround_gap_s)
            or not 0 <= self.turnaround_gap_s <= 1
        ):
            raise ValueError("turnaround_gap_s 必须是 0..1 秒的有限数")

    @property
    def device_path(self) -> str:
        return f"/dev/spidev{self.bus}.{self.device}"

    @property
    def chip_select(self) -> int:
        """片选号（Linux spidev 通过打开对应 device 节点选定 CS）。"""
        return self.device

    @property
    def turnaround_gap(self) -> float:
        """``turnaround_gap_s`` 的别名（单位：秒）。"""
        return self.turnaround_gap_s


#: 能力名 -> SpiProfile 字段；``SpiProfile.allows`` 只接受这些名字。
SPI_CAPABILITY_NAMES = (
    "read_values",
    "short_recording",
    "write_requires_ack",
    "image",
    "high_rate_vofa",
    "long_recording",
    "log_stream",
    "log_flood",
)


@dataclass(frozen=True)
class SpiProfile:
    """SPI 回退的降级预算（主机侧策略常量，不是协商结果，也不由传输层强制执行）。

    数值是原型初值，需要真机吞吐/时延测量后调整；低/中两档都只保留读值与
    短录，关闭图像、高率 VOFA、长录、LOG 流与 LOG 洪泛；写参数必须先得到
    ACK 再读回比对。
    """

    name: str
    speed_hz: int
    timeout_s: float
    retries: int
    max_slots: int
    max_groups: int
    min_period_ms: int
    short_record_seconds: int
    read_values: bool = True
    short_recording: bool = True
    write_requires_ack: bool = True
    image: bool = False
    high_rate_vofa: bool = False
    long_recording: bool = False
    log_stream: bool = False
    log_flood: bool = False

    def allows(self, capability: str) -> bool:
        if capability not in SPI_CAPABILITY_NAMES:
            raise ValueError(f"未知能力名 {capability!r}，可用：{', '.join(SPI_CAPABILITY_NAMES)}")
        return bool(getattr(self, capability))


SPI_PROFILE_LOW = SpiProfile(
    name="low",
    speed_hz=1_000_000,
    timeout_s=0.2,
    retries=2,
    max_slots=8,
    max_groups=2,
    min_period_ms=100,
    short_record_seconds=30,
)
SPI_PROFILE_MEDIUM = SpiProfile(
    name="medium",
    speed_hz=4_000_000,
    timeout_s=0.1,
    retries=2,
    max_slots=16,
    max_groups=4,
    min_period_ms=50,
    short_record_seconds=60,
)
SPI_PROFILES: Mapping[str, SpiProfile] = {
    SPI_PROFILE_LOW.name: SPI_PROFILE_LOW,
    SPI_PROFILE_MEDIUM.name: SPI_PROFILE_MEDIUM,
}

#: 两档都明确关闭的能力；测试与文档用同一份清单核对降级边界。
SPI_DISABLED_FEATURES = ("image", "high_rate_vofa", "long_recording", "log_stream", "log_flood")


def config_for_profile(
    profile: SpiProfile,
    *,
    bus: int = 0,
    device: int = 0,
    mode: int = 0,
) -> SpiConfig:
    """按档位生成 SpiConfig（速度、超时、重试取自档位；总线参数由调用方给定）。"""
    return SpiConfig(
        bus=bus,
        device=device,
        speed_hz=profile.speed_hz,
        mode=mode,
        timeout_s=profile.timeout_s,
        retries=profile.retries,
    )


# ---------------------------------------------------------------------------
# 后端：抽象接口 + Linux spidev 实现
# ---------------------------------------------------------------------------

class SpiBackend(ABC):
    """SPI 控制器后端抽象。

    ``xfer(tx)`` 必须是**一次 CS 有效区间的完整全双工传输**：返回长度等于
    ``tx`` 的 RX 字节串。split 模式下传输层每次传 512B（请求相位或响应相位
    各调用一次，中间由传输层休眠）；single 模式下每次传 1024B。后端不得
    自行把一次调用拆成多次片选；传输层不把 SPI 当字节流。
    ``ready()`` 供后端报告“可发起新事务”（例如从机 ready GPIO）；默认在
    打开后恒为 True。后端可由测试注入 fake，不需要真实硬件。
    """

    @abstractmethod
    def open(self, config: SpiConfig) -> None:
        """打开设备并应用配置；失败时抛出 SpiBackendError。"""

    @abstractmethod
    def close(self) -> None:
        """关闭设备；应可重复调用。"""

    @abstractmethod
    def xfer(self, tx: bytes) -> bytes:
        """一次 CS 有效的全双工传输（512B 或 1024B）；可抛出 TimeoutError/OSError。"""

    def ready(self) -> bool:
        return True


class SpidevBackend(SpiBackend):
    """Linux spidev 后端。

    ``spidev`` 在 ``open()`` 时才导入：本模块在无 spidev、非 Linux 环境或
    单元测试中都能导入。``spidev.xfer2(list(tx))`` 在各次调用期间保持 CS
    有效、调用结束释放：split 模式下传输层发两次 512B xfer2（两条 CS，
    中间有主机等待），single 模式下发一次 1024B xfer2（一条 CS）。
    """

    def __init__(self) -> None:
        self._spi: Any = None
        self._config: SpiConfig | None = None

    def open(self, config: SpiConfig) -> None:
        if self._spi is not None:
            raise SpiBackendError("spidev 后端已经打开")
        try:
            import spidev  # type: ignore[import-not-found]  # 延迟导入，仅 Linux 需要
        except ImportError as exc:
            raise SpiBackendError(
                "无法导入 spidev：请在 Linux 主机安装 python3-spidev/spidev，并确认板上已启用 spidev 设备节点"
            ) from exc
        spi = spidev.SpiDev()
        try:
            spi.open(config.bus, config.device)
            spi.max_speed_hz = config.speed_hz
            spi.mode = config.mode
            spi.bits_per_word = config.bits_per_word
            spi.lsbfirst = False  # 槽格式固定 MSB-first（大端位序）
        except (OSError, ValueError, AttributeError) as exc:
            try:
                spi.close()
            except Exception:  # noqa: BLE001 - 清理失败不掩盖原始打开错误
                pass
            raise SpiBackendError(f"打开 {config.device_path} 失败：{exc}") from exc
        self._spi = spi
        self._config = config

    def close(self) -> None:
        spi, self._spi = self._spi, None
        self._config = None
        if spi is not None:
            try:
                spi.close()
            except OSError:
                pass

    def xfer(self, tx: bytes) -> bytes:
        if self._spi is None:
            raise SpiBackendError("spidev 后端尚未打开")
        if len(tx) not in (SPI_SLOT_SIZE, SPI_XFER_SIZE):
            raise SpiIoError(
                f"spidev 传输长度 {len(tx)} 字节，应为 {SPI_SLOT_SIZE}（split 相位）或 {SPI_XFER_SIZE}（single 事务）"
            )
        rx = self._spi.xfer2(list(tx))
        if len(rx) != len(tx):
            raise SpiIoError(f"spidev.xfer2 返回 {len(rx)} 字节，应为 {len(tx)}")
        return bytes(rx)

    def ready(self) -> bool:
        return self._spi is not None


# ---------------------------------------------------------------------------
# 传输状态 / 计数器
# ---------------------------------------------------------------------------

COUNTER_NAMES = (
    "requests",
    "attempts",
    "transactions",
    "xfers",
    "retries",
    "continuations",
    "ok",
    "failed",
    "timeouts",
    "crc_errors",
    "bad_frames",
    "short_xfers",
    "sequence_errors",
    "io_errors",
    "rejected",
    "protocol_errors",
    "verify_errors",
    "faults",
)


def _new_counters() -> dict[str, int]:
    return {name: 0 for name in COUNTER_NAMES}


@dataclass(frozen=True)
class SpiState:
    """``SpiTransport.state()`` 的只读快照。"""

    opened: bool
    ready: bool
    faulted: bool
    fault_reason: str | None
    backend_ready: bool
    config: SpiConfig
    last_error: str | None
    counters: dict[str, int]


# ---------------------------------------------------------------------------
# agent-v2 逻辑帧适配（复用 build_frame / parse_frame / Frame / ACK 语义）
# ---------------------------------------------------------------------------

def _encode_agent_frame(command: int, sequence: int, payload: bytes) -> bytes:
    """复用 wire.build_frame 生成 v2 帧，再去掉 COBS 与 0x00 定界。

    SPI 槽位自带长度和 CRC，不需要 COBS 的字节流定界；内嵌的是
    ``<BBHH>`` 头 + 负载的原始逻辑帧，接收端用 wire.parse_frame 校验。
    """
    try:
        encoded = wire.build_frame(command, sequence, payload)
    except (wire.ProtocolError, ValueError) as exc:
        raise SpiProtocolError(f"无法编码 agent-v2 请求：{exc}") from exc
    raw = wire.cobs_decode(encoded[:-1])  # build_frame 末尾带一个 0x00 定界
    if raw is None or len(raw) > SPI_SLOT_PAYLOAD_MAX:
        raise SpiProtocolError("agent-v2 逻辑帧无法放入 SPI 槽位")
    return raw


def _accept_frame(
    frame: wire.Frame,
    command: int,
    expect: int | None,
    allowed: frozenset[int],
) -> bytes:
    """按 agent-v2 语义核对应答帧并返回负载字节。"""
    if frame.command == wire.CMD_ACK:
        if len(frame.payload) != 2:
            raise SpiProtocolError(f"ACK 负载长度 {len(frame.payload)}，应为 2")
        echoed, status = frame.payload
        if echoed != command:
            raise SpiProtocolError(f"ACK 回显命令 {echoed} 与请求命令 {command} 不一致")
        if status not in allowed:
            raise SpiRejected(command, status)
        if expect is None:
            return frame.payload
        raise SpiProtocolError(f"请求期望命令 {expect} 的应答，却收到允许的 ACK")
    if expect is not None and frame.command == expect:
        return frame.payload
    if expect is None:
        raise SpiProtocolError(f"请求只接受 ACK，却收到命令 {frame.command} 的应答")
    raise SpiProtocolError(f"应答命令 {frame.command} 与期望 {expect} 不一致")


def _validate_scalar(address: int, width: int) -> bytes:
    if type(address) is not int or not 0 < address <= 0xFFFFFFFF:
        raise SpiProtocolError("标量地址必须是 1..0xFFFFFFFF 的整数")
    if type(width) is not int or width not in (1, 2, 4):
        raise SpiProtocolError("标量宽度只支持 1/2/4 字节")
    return struct.pack("<IB", address, width)


# ---------------------------------------------------------------------------
# SpiTransport
# ---------------------------------------------------------------------------

class SpiTransport:
    """主机侧 SPI 请求/应答传输。

    公开接口：``open`` / ``close`` / ``xfer`` / ``ready`` / ``state``，以及
    基于 xfer 的便捷方法 ``ping`` / ``read_value`` / ``write_value``。
    所有命令严格一问一答；设备主动推送（GROUP_SAMPLE、LOG_EVENT、图像块）
    不属于本原型的语义，收到即按协议错误处理。

    ``sleep`` 仅用于 split 模式两次 CS 之间的等待，默认 ``time.sleep``；
    测试可注入记录函数以确定性验证 gap。``timeout_s`` 的硬时限使用
    ``Thread.join`` 的真实时钟，不经过 ``sleep``。
    """

    def __init__(
        self,
        config: SpiConfig | None = None,
        backend: SpiBackend | None = None,
        *,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        if config is None:
            config = SpiConfig()
        if not isinstance(config, SpiConfig):
            raise TypeError("config 必须是 SpiConfig")
        if backend is None:
            backend = SpidevBackend()
        if not isinstance(backend, SpiBackend):
            raise TypeError("backend 必须是 SpiBackend 实例（例如测试里的 fake 后端）")
        if not callable(sleep):
            raise TypeError("sleep 必须是可调用对象（接收秒数）")
        self._config = config
        self._backend = backend
        self._sleep = sleep
        self._lock = threading.RLock()
        self._opened = False
        self._faulted = False
        self._fault_reason: str | None = None
        self._sequence = 0
        self._last_error: str | None = None
        self._counters = _new_counters()

    # -- 生命周期 ---------------------------------------------------------

    def open(self) -> "SpiTransport":
        """打开后端并开始新会话（清空计数器与序号，清除故障标志）。"""
        with self._lock:
            if self._opened:
                raise SpiError("SPI 传输已经打开")
            self._backend.open(self._config)
            self._opened = True
            self._faulted = False
            self._fault_reason = None
            self._last_error = None
            self._sequence = 0
            self._counters = _new_counters()
            return self

    def close(self) -> None:
        """关闭后端；可重复调用。故障标志保留到下一次 open() 以便诊断。"""
        with self._lock:
            was_opened = self._opened
            self._opened = False
            if was_opened:
                self._backend.close()

    def __enter__(self) -> "SpiTransport":
        return self.open()

    def __exit__(self, exc_type: Any, exc: Any, traceback: Any) -> None:
        self.close()

    # -- 状态 -------------------------------------------------------------

    def _backend_ready(self) -> bool:
        try:
            return bool(self._backend.ready())
        except Exception:  # noqa: BLE001 - 状态探测失败按未就绪处理
            return False

    def ready(self) -> bool:
        """是否可发起新事务：已打开、未故障、后端报告就绪。"""
        with self._lock:
            return self._opened and not self._faulted and self._backend_ready()

    def state(self) -> SpiState:
        """返回当前状态与计数器快照（计数器为副本，修改不影响传输）。"""
        with self._lock:
            backend_ready = self._opened and self._backend_ready()
            return SpiState(
                opened=self._opened,
                ready=self._opened and not self._faulted and backend_ready,
                faulted=self._faulted,
                fault_reason=self._fault_reason,
                backend_ready=backend_ready,
                config=self._config,
                last_error=self._last_error,
                counters=dict(self._counters),
            )

    # -- 公开传输接口 -----------------------------------------------------

    def xfer(
        self,
        command: int,
        payload: bytes = b"",
        *,
        expect: int | None = None,
        allowed: Iterable[int] = (wire.STATUS_OK,),
        timeout: float | None = None,
        retries: int | None = None,
    ) -> bytes:
        """发送一条 agent-v2 请求并等待一个同步应答帧，返回匹配应答的负载。

        * ``expect=None``：只接受 ACK，``allowed`` 中的状态视为成功（默认仅
          ``STATUS_OK``）。
        * ``expect=<命令号>``：接受该命令的应答（同序号）；ACK 非 OK 或 ACK
          回显错误一律按 ``SpiRejected``/``SpiProtocolError`` 处理。
        * 重试换用新的槽/v2 序号；每次尝试都是一次新的 REQUEST 事务。
        * 返回：ACK 的 2 字节负载 ``<请求命令, 状态>``，或期望应答的 payload。
        """
        self._validate_request_args(command, payload, expect, timeout, retries)
        data = bytes(payload)
        allowed_set = self._validate_allowed(allowed)
        timeout_s = self._config.timeout_s if timeout is None else float(timeout)
        retry_count = self._config.retries if retries is None else retries
        return self._request(
            command,
            data,
            expect=expect,
            allowed=allowed_set,
            timeout_s=timeout_s,
            retries=retry_count,
            validate=None,
        )

    def ping(self) -> bool:
        """发送 PING(15)，要求标准 ACK status=0；失败抛异常。"""
        self.xfer(wire.CMD_PING)
        return True

    def read_value(self, address: int, width: int) -> bytes:
        """READ(13) -> READ_VALUE(14)：地址 ``<IB>``，返回恰好 ``width`` 字节。"""
        request = _validate_scalar(address, width)

        def validate(data: bytes) -> None:
            if len(data) != width:
                raise SpiProtocolError(f"READ_VALUE 返回 {len(data)} 字节，期望 {width} 字节")

        return self._request(
            wire.CMD_READ,
            request,
            expect=wire.CMD_READ_VALUE,
            allowed=frozenset({wire.STATUS_OK}),
            timeout_s=self._config.timeout_s,
            retries=self._config.retries,
            validate=validate,
        )

    def write_value(self, address: int, data: bytes) -> bytes:
        """WRITE(4) -> ACK(OK) 后立刻 READ(13) 读回比对，返回读回的字节。

        写参数必须得到 ACK status=0 才算下发成功；ACK 非 OK 抛
        ``SpiRejected``，不会继续读回。ACK 成功后读回值与写入不一致抛
        ``SpiVerifyError`` 并计入 ``verify_errors``。
        """
        raw = _as_bytes(data, "写入数据")
        request = _validate_scalar(address, len(raw))
        if len(raw) not in (1, 2, 4):
            raise SpiProtocolError("标量写入长度只支持 1/2/4 字节")
        self.xfer(wire.CMD_WRITE, request + raw)
        seen = self.read_value(address, len(raw))
        if seen != raw:
            with self._lock:
                self._counters["verify_errors"] += 1
                self._last_error = (
                    f"SpiVerifyError: 写入 {raw.hex()} 后读回 {seen.hex()} 不一致"
                )
            raise SpiVerifyError(f"地址 0x{address:08x} 写入 {raw.hex()} 后读回 {seen.hex()} 不一致")
        return seen

    # -- 内部实现 ---------------------------------------------------------

    @staticmethod
    def _validate_allowed(allowed: Iterable[int]) -> frozenset[int]:
        try:
            values = tuple(allowed)
        except TypeError as exc:
            raise SpiProtocolError("allowed 必须是状态码的可迭代对象") from exc
        if not values:
            raise SpiProtocolError("allowed 不能为空")
        for status in values:
            if type(status) is not int or not 0 <= status <= 0xFF:
                raise SpiProtocolError(f"ACK 状态码非法：{status!r}")
        return frozenset(values)

    def _validate_request_args(
        self,
        command: int,
        payload: Any,
        expect: int | None,
        timeout: float | None,
        retries: int | None,
    ) -> None:
        if type(command) is not int or not 0 <= command <= 0xFF:
            raise SpiProtocolError("command 必须是 0..255 的整数")
        if not isinstance(payload, (bytes, bytearray, memoryview)):
            raise SpiProtocolError("payload 必须是 bytes/bytearray/memoryview")
        if len(payload) > wire.V2_PAYLOAD:
            raise SpiProtocolError(f"payload {len(payload)} 字节超过 agent-v2 上限 {wire.V2_PAYLOAD}")
        if expect is not None and (type(expect) is not int or not 0 <= expect <= 0xFF):
            raise SpiProtocolError("expect 必须是 0..255 的整数或 None")
        if expect == wire.CMD_ACK:
            raise SpiProtocolError("expect 不能是 ACK；只接受 ACK 时请使用 expect=None")
        if timeout is not None and (
            type(timeout) not in (int, float) or not math.isfinite(timeout) or timeout <= 0
        ):
            raise SpiProtocolError("timeout 必须是有限正数（秒）或 None")
        if retries is not None and (type(retries) is not int or not 0 <= retries <= 10):
            raise SpiProtocolError("retries 必须是 0..10 的整数或 None")

    def _record_failure(self, exc: SpiError) -> None:
        if exc.counter:
            self._counters[exc.counter] = self._counters.get(exc.counter, 0) + 1

    def _request(
        self,
        command: int,
        payload: bytes,
        *,
        expect: int | None,
        allowed: frozenset[int],
        timeout_s: float,
        retries: int,
        validate: Callable[[bytes], None] | None,
    ) -> bytes:
        with self._lock:
            if not self._opened:
                raise SpiNotReadyError("SPI 传输尚未打开")
            if self._faulted:
                raise SpiNotReadyError(
                    f"SPI 传输已故障：{self._fault_reason or '未知原因'}；请 close() 后重新 open()"
                )
            if not self._backend_ready():
                raise SpiNotReadyError("SPI 后端报告从机未就绪")
            self._counters["requests"] += 1
            attempts = 1 + retries
            for index in range(attempts):
                if index:
                    self._counters["retries"] += 1
                self._sequence = (self._sequence + 1) & 0xFFFF
                sequence = self._sequence
                self._counters["attempts"] += 1
                try:
                    result = self._attempt(command, sequence, payload, expect, allowed, timeout_s)
                    if validate is not None:
                        validate(result)
                except SpiError as exc:
                    self._record_failure(exc)
                    self._last_error = f"{type(exc).__name__}: {exc}"
                    if exc.retryable and index + 1 < attempts:
                        continue
                    self._counters["failed"] += 1
                    raise
                except Exception as exc:  # noqa: BLE001 - 非协议异常计入失败但不重试
                    self._last_error = f"{type(exc).__name__}: {exc}"
                    self._counters["failed"] += 1
                    raise
                self._counters["ok"] += 1
                self._last_error = None
                return result
            raise AssertionError("unreachable")  # pragma: no cover

    def _attempt(
        self,
        command: int,
        sequence: int,
        payload: bytes,
        expect: int | None,
        allowed: frozenset[int],
        timeout_s: float,
    ) -> bytes:
        """一次逻辑尝试：REQUEST 事务 + 可选 CONTINUE 分片 + v2 语义核对。"""
        raw = _encode_agent_frame(command, sequence, payload)
        request_slot = encode_slot(SPI_SLOT_REQUEST, sequence, raw)
        response = decode_slot(
            self._exchange(request_slot, timeout_s),
            expected_kind=SPI_SLOT_RESPONSE,
            expected_sequence=sequence,
        )
        fragments = [response.payload]
        while response.more:
            if len(fragments) >= SPI_MAX_RESPONSE_SLOTS:
                raise SpiFramingError(
                    f"响应分片超过 {SPI_MAX_RESPONSE_SLOTS} 个槽位", kind="fragments"
                )
            self._counters["continuations"] += 1
            continuation = encode_slot(SPI_SLOT_CONTINUE, sequence, b"")
            response = decode_slot(
                self._exchange(continuation, timeout_s),
                expected_kind=SPI_SLOT_RESPONSE,
                expected_sequence=sequence,
            )
            fragments.append(response.payload)
        raw = b"".join(fragments)
        frame = wire.parse_frame(raw)
        if frame is None:
            raise SpiProtocolError("响应负载不是合法的 agent-v2 逻辑帧")
        if frame.sequence != sequence:
            raise SpiSequenceError(
                f"agent-v2 应答序号 {frame.sequence} 与当前请求序号 {sequence} 不一致"
            )
        return _accept_frame(frame, command, expect, allowed)

    def _exchange(self, request_slot: bytes, timeout_s: float) -> bytes:
        """完成一次“请求槽 -> 响应槽”交换并返回 512 字节响应槽。

        * split（默认）：两次 512B xfer（两条 CS），中间按配置休眠
          ``turnaround_gap_s``。第一次只送请求槽（RX 忽略），第二次只送
          512B 全零占位以读出响应槽。
        * single：一次 1024B xfer（一条 CS）= 请求槽 + 512B 全零占位，
          RX 的后 512 字节是响应槽，前 512 字节忽略。要求从机在第二段
          512B 时钟开始前已经备好响应。

        一次交换计一次 ``transactions``；每次后端 xfer 计一次 ``xfers``
        （split 为 2，single 为 1）。短读按 ``short_xfers`` 处理并触发重试。
        """
        if len(request_slot) != SPI_SLOT_SIZE:
            raise SpiProtocolError(f"请求槽长度 {len(request_slot)}，应为 {SPI_SLOT_SIZE}")
        self._counters["transactions"] += 1
        if self._config.turnaround_mode == "split":
            echo = self._call_backend(request_slot, timeout_s)
            if len(echo) != SPI_SLOT_SIZE:
                raise SpiFramingError(
                    f"SPI 请求相位返回 {len(echo)} 字节，应为 {SPI_SLOT_SIZE} 字节",
                    kind="short",
                )
            gap = self._config.turnaround_gap_s
            if gap > 0:
                self._sleep(gap)
            response = self._call_backend(SPI_DUMMY_SLOT, timeout_s)
            if len(response) != SPI_SLOT_SIZE:
                raise SpiFramingError(
                    f"SPI 响应相位返回 {len(response)} 字节，应为 {SPI_SLOT_SIZE} 字节",
                    kind="short",
                )
            return response
        rx = self._call_backend(request_slot + SPI_DUMMY_SLOT, timeout_s)
        if len(rx) != SPI_XFER_SIZE:
            raise SpiFramingError(
                f"SPI 事务返回 {len(rx)} 字节，应为 {SPI_XFER_SIZE} 字节", kind="short"
            )
        return rx[SPI_SLOT_SIZE:]

    def _call_backend(self, tx: bytes, timeout_s: float) -> bytes:
        """在工作线程中执行一次后端 xfer（一个 CS 相位），并施加主机硬时限。

        后端主动抛出 ``TimeoutError``（线程已结束）视为可重试；主机 join 到期
        而线程仍存活，视为后端阻塞、总线状态未知，置 faulted 且不重试。
        """
        outcome: dict[str, Any] = {}
        self._counters["xfers"] += 1

        def worker() -> None:
            try:
                outcome["rx"] = self._backend.xfer(tx)
            except Exception as exc:  # noqa: BLE001 - 传回调用线程统一分类
                outcome["exc"] = exc

        thread = threading.Thread(target=worker, name="spi-xfer", daemon=True)
        thread.start()
        thread.join(timeout_s)
        if thread.is_alive():
            self._faulted = True
            self._fault_reason = f"SPI 相位（后端 xfer）超过主机时限 {timeout_s:.3f}s，后端调用仍阻塞"
            self._counters["faults"] += 1
            raise SpiTimeoutError(
                self._fault_reason + "；请 close() 后重新 open()", retryable=False
            )
        exc = outcome.get("exc")
        if exc is not None:
            if isinstance(exc, SpiError):
                raise exc
            if isinstance(exc, TimeoutError):
                raise SpiTimeoutError("SPI 后端报告事务超时", retryable=True) from exc
            if isinstance(exc, OSError):
                raise SpiIoError(f"SPI 后端 I/O 错误：{exc}") from exc
            raise SpiBackendError(f"SPI 后端异常：{exc!r}") from exc
        rx = outcome.get("rx")
        if not isinstance(rx, (bytes, bytearray, memoryview)):
            raise SpiBackendError(f"SPI 后端返回了非字节结果：{type(rx).__name__}")
        return bytes(rx)


__all__ = [
    "COUNTER_NAMES",
    "SPI_CAPABILITY_NAMES",
    "SPI_DISABLED_FEATURES",
    "SPI_DUMMY_SLOT",
    "SPI_FLAG_MORE",
    "SPI_FRAME_VERSION",
    "SPI_MAGIC",
    "SPI_MAX_RESPONSE_SLOTS",
    "SPI_PROFILES",
    "SPI_PROFILE_LOW",
    "SPI_PROFILE_MEDIUM",
    "SPI_SLOT_CONTINUE",
    "SPI_SLOT_HEADER_SIZE",
    "SPI_SLOT_KINDS",
    "SPI_SLOT_PAYLOAD_MAX",
    "SPI_SLOT_REQUEST",
    "SPI_SLOT_RESPONSE",
    "SPI_SLOT_SIZE",
    "SPI_TURNAROUND_MODES",
    "SPI_XFER_SIZE",
    "SpiBackend",
    "SpiBackendError",
    "SpiConfig",
    "SpiError",
    "SpiFramingError",
    "SpiIoError",
    "SpiNotReadyError",
    "SpiProfile",
    "SpiProtocolError",
    "SpiRejected",
    "SpiSequenceError",
    "SpiSlot",
    "SpiState",
    "SpiTimeoutError",
    "SpiTransport",
    "SpiVerifyError",
    "SpidevBackend",
    "config_for_profile",
    "crc16_ccitt_false",
    "decode_slot",
    "encode_slot",
]
