"""PC 在线镜像录制的独立样本流协议 / 缓冲原型（只依赖标准库）。

这个模块**不接入**现有应用、不替换 Edge 录制，也不修改任何既有传输：

* 服务端（Edge 镜像侧）用 :class:`StreamEncoder` 把已选样本编码为 ``SCSF`` 帧，
  可直接发帧（``encode_batch`` / ``skip`` / ``resume`` / ``heartbeat`` / ``end``），
  也可使用内置有界队列（``enqueue`` / ``drain``）实现背压、过期与丢批 GAP。
* 客户端（PC 镜像侧）用 :class:`StreamDecoder` 增量解析字节流：任意分片/粘包、
  CRC 校验、应用层重组、逐通道序号缺口占位、显式 GAP、时间锚点、会话切换与重连。
* 镜像样本流是 **派生、可缺口** 的副本；权威数据始终是 Edge 自己的录制/MCAP。
  本原型不写 MCAP / SQLite，不实现网络传输、鉴权或重试。

线格式 v1（全部小端）::

    +---------------------------------------------------------------+
    | magic "SCSF"(4) | ver(1) | type(1) | flags(1) | reserved(1)   |
    | frag_index u16 | frag_count u16 | session_id 16B              |
    | source_us u64 | frame_seq u64 | body_len u32                 |
    +---------------------------------------------------------------+
    | body (body_len bytes；仅 BATCH 可 zlib 压缩)                 |
    +---------------------------------------------------------------+
    | crc32 u32（覆盖 header + body；CRC-32/ISO-HDLC，即 zlib.crc32）|
    +---------------------------------------------------------------+

详细字段、语义与带宽估算见 ``docs/样本流协议原型.md``。

术语：一个 encoder/decoder 只服务一个 session；``channel`` 是镜像流内的通道号
（1..65535），``seq`` 是该通道的**镜像流序号**（u32，0 起，按 2**32 回绕），用于
传输缺口检测/重连；它与固件 protocol v2 的组号、MCU 源序号、MCAP 的 channel id
都不是同一个编号。每条样本还携带和现有 MCAP/索引一致的 ``var_key``（128-bit，
线上 16 字节 raw，规范文本 32 位小写 hex）、源侧 ``generation``（u32）与
``mcu_seq``（u32，MCU ``GROUP_SAMPLE`` 的样本序号 / Edge ``Recorder.feed`` 的
sample seq / MCAP 的 seq）。``generation``/``mcu_seq`` 是**源元数据**，用于与 Edge
权威历史对账；缺口判定与重连仍以连续的镜像流 ``seq`` 为准。

v1 不携带 channel/name/unit 元数据表（由 Edge 索引接口/外层元数据提供），GAP 的
区间也是镜像流 ``seq`` 而非 ``mcu_seq``；细节与未实现边界见文档。
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field, replace
from enum import IntEnum
import struct
import time
import zlib
from typing import Callable, Iterable, Mapping

__all__ = [
    "MAGIC", "VERSION", "SESSION_BYTES", "FRAME_OVERHEAD",
    "FRAME_START", "FRAME_BATCH", "FRAME_GAP", "FRAME_HEARTBEAT", "FRAME_END",
    "FLAG_COMPRESSED", "MAX_FRAME_BYTES", "MAX_BATCH_SAMPLES", "MAX_BATCH_BYTES",
    "MAX_FRAGMENTS", "QUEUE_MAX_BATCHES", "QUEUE_MAX_BYTES", "QUEUE_MAX_AGE_MS",
    "BACKPRESSURE_HIGH_WATERMARK", "GAP_REASON_CODES", "END_REASON_CODES",
    "SampleType", "SAMPLE_TYPE_SIZES", "Sample", "TimeAnchor", "ResumeState",
    "SessionStart", "SampleBatch", "GapPlaceholder", "Heartbeat", "SessionEnd",
    "SessionChanged", "FragmentLost", "StreamIssue", "EncoderStats", "DecoderStats",
    "DroppedRange", "EnqueueResult", "EncodedBatch", "SeqRange",
    "StreamError", "ProtocolError", "StreamStateError", "StreamClosedError",
    "FrameTooLargeError", "ResumeMismatchError",
    "StreamEncoder", "StreamDecoder", "session_bytes", "session_text",
    "var_key_bytes", "var_key_text",
]


# ---------------------------------------------------------------------------
# 协议常量与默认上限
# ---------------------------------------------------------------------------

MAGIC = b"SCSF"
VERSION = 1
SESSION_BYTES = 16


class FrameType(IntEnum):
    """帧类型（u8）。"""

    START = 1       # 会话开始 / 重连时重发；携带时间锚点
    BATCH = 2       # 一批样本（可分片、可压缩）
    GAP = 3         # 显式缺口占位（按 channel + seq 区间）
    HEARTBEAT = 4   # 心跳 / 活性提示；空 body
    END = 5         # 会话结束；body 为原因码


FRAME_START = int(FrameType.START)
FRAME_BATCH = int(FrameType.BATCH)
FRAME_GAP = int(FrameType.GAP)
FRAME_HEARTBEAT = int(FrameType.HEARTBEAT)
FRAME_END = int(FrameType.END)
FRAME_TYPES = frozenset(int(item) for item in FrameType)

#: flags bit0：BATCH 的 body 经过 zlib 压缩（其它位保留必须为 0）。
FLAG_COMPRESSED = 0x01
KNOWN_FLAGS = FLAG_COMPRESSED

# 帧头：magic 4s; version/type/flags/reserved 各 B; frag_index/frag_count 各 H;
# session 16s; source_us Q; frame_seq Q（u64）; body_len I。共 48 字节。
FRAME_HEADER = struct.Struct("<4sBBBBHH16sQQI")
FRAME_TRAILER = struct.Struct("<I")
FRAME_HEADER_BYTES = FRAME_HEADER.size          # 48
FRAME_TRAILER_BYTES = FRAME_TRAILER.size        # 4
FRAME_OVERHEAD = FRAME_HEADER_BYTES + FRAME_TRAILER_BYTES  # 52

BATCH_COUNT = struct.Struct("<H")
SAMPLE_RECORD = struct.Struct("<HBB16sIIIQ")    # channel,type,size,var_key,generation,mcu_seq,seq,source_us
SAMPLE_RECORD_HEADER_BYTES = SAMPLE_RECORD.size  # 40
START_BODY = struct.Struct("<QQ")               # source_anchor_us, epoch_anchor_ms
GAP_BODY = struct.Struct("<HBBI16sII")          # channel,reason,reserved,generation,var_key,from_seq,count
END_BODY = struct.Struct("<B")                  # reason code

_U32_MAX = 0xFFFFFFFF
_U64_MAX = 0xFFFFFFFFFFFFFFFF
SEQ_MOD = 1 << 32
SEQ_MASK = SEQ_MOD - 1
_HALF_SEQ = 1 << 31
FRAME_SEQ_MOD = 1 << 64
FRAME_SEQ_MASK = FRAME_SEQ_MOD - 1
_HALF_FRAME_SEQ = 1 << 63

#: 默认 / 推荐上限；实例可在构造时调小或调大（有硬上限，防止畸形配置）。
MAX_FRAME_BYTES = 16 * 1024
MAX_BATCH_SAMPLES = 2048
MAX_BATCH_BYTES = 256 * 1024
MAX_FRAGMENTS = 64

#: 硬上限（构造函数不允许超过；用于约束解码器的内存与解压规模）。
MAX_FRAME_BYTES_HARD = 1024 * 1024
MAX_BATCH_SAMPLES_HARD = 0xFFFF
MAX_BATCH_BYTES_HARD = 16 * 1024 * 1024
MAX_FRAGMENTS_HARD = 256

#: 单帧 payload 至少能容纳 BATCH 计数 + 一条最小记录（40 字节头 + 1 字节值）。
MIN_FRAME_BYTES = FRAME_OVERHEAD + BATCH_COUNT.size + SAMPLE_RECORD_HEADER_BYTES + 1
MIN_BATCH_BYTES = BATCH_COUNT.size + SAMPLE_RECORD_HEADER_BYTES + 1

#: 未知/未绑定 var_key 时的占位（16 字节全零的规范文本）；真实索引 key 不会全零。
ZERO_VAR_KEY = "0" * 32

#: 有界队列默认值。注意：队列只计已编码的 BATCH 帧（含其分片），
#: START/GAP 控制帧不占配额，但会被完整保留直到 drain。
QUEUE_MAX_BATCHES = 64
QUEUE_MAX_BYTES = 1024 * 1024
QUEUE_MAX_AGE_MS = 2000
#: queue_pressure 达到该水位时 ``StreamEncoder.backpressured`` 为 True。
BACKPRESSURE_HIGH_WATERMARK = 0.8

COMPRESSION_LEVEL = 6
COMPRESSION_MIN_BYTES = 64

GAP_REASON_CODES = {
    "backpressure": 1,     # 有界队列满，丢最旧批
    "expired": 2,          # 有界队列 TTL 过期
    "reconnect": 3,        # 重连：客户端 checkpoint 到服务端 next_seq 之间缺失
    "encoder_dropped": 4,  # 服务端在编码前/入队前已主动丢弃
    "upstream_gap": 5,     # 源侧/MCU 侧缺口，由 Edge 转发占位
}
GAP_REASON_NAMES = {code: name for name, code in GAP_REASON_CODES.items()}
IMPLICIT_GAP_REASON = "missing"     # 仅由解码器序号跳变推断，不存在于线上

END_REASON_CODES = {"normal": 0, "error": 1}
END_REASON_NAMES = {code: name for name, code in END_REASON_CODES.items()}

MAX_ISSUES = 64


# ---------------------------------------------------------------------------
# 异常与通用校验
# ---------------------------------------------------------------------------

class StreamError(ValueError):
    """样本流原型相关错误的基类（不用于网络 I/O，本模块没有 I/O）。"""


class ProtocolError(StreamError):
    """调用方或配置违反了协议约束。"""


class StreamStateError(StreamError):
    """在错误的生命周期状态下调用（如 end 后继续编码）。"""


class StreamClosedError(StreamStateError):
    """编码器已 ``end()``。"""


class FrameTooLargeError(StreamError):
    """单条样本无法装入当前 max_frame_bytes / max_batch_bytes / max_fragments。"""


class ResumeMismatchError(StreamError):
    """重连 checkpoint 与编码器会话/序号状态不一致，必须换新 session。"""


def _require_int(value, name, low, high):
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} 必须是整数")
    if not low <= value <= high:
        raise ValueError(f"{name} 超出范围 [{low}, {high}]：{value!r}")
    return value


def _check_limits(*, max_frame_bytes, max_batch_samples, max_batch_bytes, max_fragments):
    _require_int(max_frame_bytes, "max_frame_bytes", MIN_FRAME_BYTES, MAX_FRAME_BYTES_HARD)
    _require_int(max_batch_samples, "max_batch_samples", 1, MAX_BATCH_SAMPLES_HARD)
    _require_int(max_batch_bytes, "max_batch_bytes", MIN_BATCH_BYTES, MAX_BATCH_BYTES_HARD)
    _require_int(max_fragments, "max_fragments", 1, MAX_FRAGMENTS_HARD)


def session_bytes(value: str | bytes | bytearray | memoryview) -> bytes:
    """把 session_id 规范为 16 字节：接受 16 字节原始值或 32 位 hex 字符串。

    项目现有录制会话 id 是 ``uuid4().hex``（32 位小写 hex），因此这里沿用该
    文本形式作为规范表示；线上传输 16 字节原始值。
    """

    if isinstance(value, str):
        if len(value) != SESSION_BYTES * 2:
            raise ValueError("session_id 字符串必须是 32 位十六进制")
        try:
            raw = bytes.fromhex(value)
        except ValueError:
            raise ValueError("session_id 字符串必须是 32 位十六进制") from None
        if len(raw) != SESSION_BYTES:
            raise ValueError("session_id 字符串必须是 32 位十六进制")
        return raw
    if isinstance(value, (bytes, bytearray, memoryview)):
        raw = bytes(value)
        if len(raw) != SESSION_BYTES:
            raise ValueError("session_id 必须是 16 字节原始值或 32 位十六进制字符串")
        return raw
    raise TypeError("session_id 必须是 16 字节原始值或 32 位十六进制字符串")


def session_text(value: str | bytes | bytearray | memoryview) -> str:
    """返回 session_id 的规范文本：32 位小写 hex。"""

    return session_bytes(value).hex()


def var_key_bytes(value: str | bytes | bytearray | memoryview) -> bytes:
    """把变量 key 规范为线上 16 字节 raw。

    项目索引/API/MCAP 里的 ``var_key`` 是 32 位十六进制文本（128-bit），现有
    ``RemoteTransport`` 的 UDP 样本也用 ``<16s...>`` 原样传 16 字节。本模块沿用：
    接受 32 位 hex 字符串或 16 字节 bytes-like，线上固定 16 字节。
    """

    if isinstance(value, str):
        if len(value) != 32:
            raise ValueError("var_key 字符串必须是 32 位十六进制（128-bit 变量 key）")
        try:
            raw = bytes.fromhex(value)
        except ValueError:
            raise ValueError("var_key 字符串必须是 32 位十六进制（128-bit 变量 key）") from None
        if len(raw) != 16:
            raise ValueError("var_key 字符串必须是 32 位十六进制（128-bit 变量 key）")
        return raw
    if isinstance(value, (bytes, bytearray, memoryview)):
        raw = bytes(value)
        if len(raw) != 16:
            raise ValueError("var_key 必须是 16 字节原始值或 32 位十六进制字符串")
        return raw
    raise TypeError("var_key 必须是 16 字节原始值或 32 位十六进制字符串")


def var_key_text(value: str | bytes | bytearray | memoryview) -> str:
    """返回变量 key 的规范文本：32 位小写 hex。"""

    return var_key_bytes(value).hex()


# ---------------------------------------------------------------------------
# 样本类型、时间锚点、事件与统计
# ---------------------------------------------------------------------------

class SampleType(IntEnum):
    """样本标量类型（u8）。值在线格式中按小端 IEEE-754 / 二进制补码编码。"""

    BOOL = 1
    I8 = 2
    U8 = 3
    I16 = 4
    U16 = 5
    I32 = 6
    U32 = 7
    I64 = 8
    U64 = 9
    F32 = 10
    F64 = 11


_SAMPLE_FORMATS = {
    SampleType.BOOL: "<B",
    SampleType.I8: "<b",
    SampleType.U8: "<B",
    SampleType.I16: "<h",
    SampleType.U16: "<H",
    SampleType.I32: "<i",
    SampleType.U32: "<I",
    SampleType.I64: "<q",
    SampleType.U64: "<Q",
    SampleType.F32: "<f",
    SampleType.F64: "<d",
}
#: 每种类型线上 payload 的固定字节数；BATCH 记录中的 ``value_size`` 必须相等。
SAMPLE_TYPE_SIZES = {kind: struct.calcsize(fmt) for kind, fmt in _SAMPLE_FORMATS.items()}
_INT_TYPES = frozenset(SampleType) - {SampleType.BOOL, SampleType.F32, SampleType.F64}


def _pack_value(value_type: SampleType, value):
    """把标量编码成 payload 字节；非法值在修改任何编码器状态前抛出 ValueError。"""

    if value_type is SampleType.BOOL:
        if isinstance(value, bool):
            return struct.pack("<B", 1 if value else 0)
        if isinstance(value, int) and value in (0, 1):
            return struct.pack("<B", value)
        raise ValueError(f"BOOL 样本只接受 bool 或 0/1，收到 {value!r}")
    fmt = _SAMPLE_FORMATS[value_type]
    if value_type in (SampleType.F32, SampleType.F64):
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f"{value_type.name} 样本需要数值，收到 {value!r}")
        try:
            return struct.pack(fmt, float(value))
        except (struct.error, OverflowError) as exc:
            raise ValueError(f"{value_type.name} 样本超出可表示范围：{value!r}") from exc
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{value_type.name} 样本需要整数，收到 {value!r}")
    try:
        return struct.pack(fmt, value)
    except struct.error as exc:
        raise ValueError(f"{value_type.name} 样本超出范围：{value!r}") from exc


def _unpack_value(value_type: SampleType, payload: bytes):
    value = struct.unpack(_SAMPLE_FORMATS[value_type], payload)[0]
    if value_type is SampleType.BOOL:
        return bool(value)
    return value


@dataclass(frozen=True)
class Sample:
    """一条镜像样本。

    * ``var_key``：项目 128-bit 变量 key；接受 32 位 hex 字符串或 16 字节 raw，
      ``__post_init__`` 规范为 32 位小写 hex 字符串（线上编码为 16 字节 raw）。
    * ``seq``：镜像流通道序号（省略时由 :class:`StreamEncoder` 按通道从 0 自动分配，
      跨 generation 连续）。它是缺口检测/重连的唯一依据。
    * ``generation`` / ``mcu_seq``：源侧 MCU 组 generation 与 MCU 样本序号
      （Edge ``Recorder.feed`` 的 sample[4] 与 sample[1]）。仅作源元数据用于与
      Edge MCU/MCAP/历史对账，不参与镜像流缺口判定。``mcu_seq=None`` 时编码器
      填与 ``seq`` 相同的值（便利/测试；真实 Edge 镜像必须显式传源序）。
    * ``source_us``：源侧单调微秒时钟；需配合 :class:`TimeAnchor` 换算墙钟。
    """

    channel: int
    var_key: str | bytes
    value_type: SampleType
    value: bool | int | float
    source_us: int
    seq: int | None = None
    generation: int = 0
    mcu_seq: int | None = None

    def __post_init__(self):
        _require_int(self.channel, "channel", 1, 0xFFFF)
        object.__setattr__(self, "var_key", var_key_text(self.var_key))
        _require_int(self.source_us, "source_us", 0, _U64_MAX)
        if self.seq is not None:
            _require_int(self.seq, "seq", 0, SEQ_MASK)
        _require_int(self.generation, "generation", 0, _U32_MAX)
        if self.mcu_seq is not None:
            _require_int(self.mcu_seq, "mcu_seq", 0, _U32_MAX)
        vtype = self.value_type
        if isinstance(vtype, bool):
            raise ValueError("value_type 必须是 SampleType")
        if not isinstance(vtype, SampleType):
            try:
                vtype = SampleType(int(vtype))
            except (TypeError, ValueError):
                raise ValueError(f"未知样本类型：{self.value_type!r}") from None
            object.__setattr__(self, "value_type", vtype)


@dataclass(frozen=True)
class TimeAnchor:
    """时间锚点：源侧单调微秒 ↔ Edge 墙钟毫秒，语义与现有历史查询一致。

    换算：``epoch_ms = epoch_anchor_ms + (source_us - source_anchor_us) // 1000``。
    这是 **估算** 的墙钟映射（受 Edge 校时/时钟漂移影响）；排序、缺口与回放应以
    ``source_us`` 和 ``seq`` 为准。同一 session 的锚点必须稳定，重连不得更换。
    """

    source_anchor_us: int
    epoch_anchor_ms: int

    def __post_init__(self):
        _require_int(self.source_anchor_us, "source_anchor_us", 0, _U64_MAX)
        _require_int(self.epoch_anchor_ms, "epoch_anchor_ms", 0, _U64_MAX)

    def to_epoch_ms(self, source_us: int) -> int:
        _require_int(source_us, "source_us", 0, _U64_MAX)
        return self.epoch_anchor_ms + (source_us - self.source_anchor_us) // 1000


@dataclass(frozen=True)
class ResumeState:
    """解码器检查点：每个已观察通道“期望的下一个序号”。

    ``channels`` 为 ``{channel: next_seq}``。它只覆盖已在该解码器上出现过（或有
    显式 GAP 锚定）的通道；解码器从未观察过的通道在重连后的第一条样本处重新定基线。
    """

    session_id: str
    channels: Mapping[int, int] = field(default_factory=dict)

    def __post_init__(self):
        object.__setattr__(self, "session_id", session_text(self.session_id))
        if not isinstance(self.channels, Mapping):
            raise TypeError("ResumeState.channels 必须是 channel -> next_seq 映射")
        clean = {}
        for channel, expected in self.channels.items():
            _require_int(channel, "channel", 1, 0xFFFF)
            _require_int(expected, "next_seq", 0, SEQ_MASK)
            clean[channel] = expected
        object.__setattr__(self, "channels", clean)


@dataclass(frozen=True)
class SessionStart:
    """收到 START（首次或重连重发）；``anchor`` 始终是当前 session 的有效锚点。"""

    session_id: str
    frame_seq: int
    anchor: TimeAnchor
    repeated: bool = False


@dataclass(frozen=True)
class SampleBatch:
    """成功重组并校验的一批样本（已剔除重复/迟到样本；见 ``DecoderStats``）。"""

    session_id: str
    batch_id: int
    source_us: int
    samples: tuple[Sample, ...]


@dataclass(frozen=True)
class GapPlaceholder:
    """缺口占位；PC 侧应写“缺口/未知区间”，不得伪造样本或时间点。

    * ``source == "sequence"``：由序号跳变推断（``reason == "missing"``, ``reason_code == 0``）。
    * ``source == "explicit"``：来自线上 GAP 帧（reason/reason_code 取自帧）。
    * ``from_seq``/``to_seq``/``count`` 是**镜像流 seq** 区间，不是 MCU ``mcu_seq``；
      ``generation``/``var_key`` 是帧携带的源上下文提示；GAP v1 不带 mcu_seq 区间。
    * ``detected_source_us`` 只是检测时的提示时间（触发样本时间或 GAP 帧头的
      ``source_us``），**不是**缺失区间的时间戳；缺失样本的真实 source_us 未知。
    """

    session_id: str
    channel: int
    var_key: str
    generation: int
    from_seq: int
    to_seq: int
    count: int
    reason: str
    reason_code: int
    source: str
    detected_source_us: int


@dataclass(frozen=True)
class Heartbeat:
    session_id: str
    frame_seq: int
    source_us: int


@dataclass(frozen=True)
class SessionEnd:
    session_id: str
    frame_seq: int
    reason: str
    reason_code: int


@dataclass(frozen=True)
class SessionChanged:
    """活动 session 切换（先于新 session 的 START/BATCH 事件发出）。"""

    previous: str | None
    current: str
    frame_seq: int


@dataclass(frozen=True)
class FragmentLost:
    """一个多分片 BATCH 未收齐就被后续帧/END/会话切换判为丢失。

    逐通道缺口仍由后续样本的序号跳变给出；本事件只报告“这一批没收全”。
    """

    session_id: str
    frame_seq: int
    received_fragments: int
    fragment_count: int


@dataclass(frozen=True)
class StreamIssue:
    """最近的非致命协议/载荷问题（完整计数见 DecoderStats；最多保留 MAX_ISSUES 条）。"""

    kind: str
    detail: str


StreamEvent = (
    SessionStart | SampleBatch | GapPlaceholder | Heartbeat | SessionEnd
    | SessionChanged | FragmentLost
)


@dataclass
class EncoderStats:
    """编码器累计计数。wire_bytes 统计“已构造”的帧（含随后被队列丢弃的帧）。"""

    start_frames: int = 0
    batches: int = 0
    samples: int = 0
    frames: int = 0
    wire_bytes: int = 0
    gap_frames: int = 0
    heartbeat_frames: int = 0
    end_frames: int = 0
    dropped_batches: int = 0
    expired_batches: int = 0
    dropped_samples: int = 0


@dataclass
class DecoderStats:
    """解码器累计计数。"""

    bytes_in: int = 0
    bytes_discarded: int = 0
    frames_ok: int = 0
    crc_errors: int = 0
    resync_events: int = 0
    header_errors: int = 0
    protocol_errors: int = 0
    payload_errors: int = 0
    batches: int = 0
    samples: int = 0
    fragment_frames: int = 0
    fragment_errors: int = 0
    incomplete_frames: int = 0
    implicit_gaps: int = 0
    explicit_gaps: int = 0
    duplicate_gap_frames: int = 0
    duplicate_samples: int = 0
    anchor_conflicts: int = 0
    heartbeats: int = 0
    ends: int = 0
    sessions: int = 0
    session_switches: int = 0


@dataclass(frozen=True)
class SeqRange:
    """一个通道上连续分配/连续的序号区间。"""

    channel: int
    var_key: str
    first_seq: int
    count: int
    generation: int = 0

    @property
    def last_seq(self) -> int:
        return (self.first_seq + self.count - 1) & SEQ_MASK


@dataclass(frozen=True)
class DroppedRange:
    """因队列过期/溢出被丢弃的序号区间（同时已生成对应 GAP 帧）。"""

    channel: int
    var_key: str
    from_seq: int
    count: int
    reason: str
    generation: int = 0

    @property
    def last_seq(self) -> int:
        return (self.from_seq + self.count - 1) & SEQ_MASK


@dataclass(frozen=True)
class EnqueueResult:
    """一次 ``StreamEncoder.enqueue`` 的结果报告。

    ``batches``/``samples`` 是本次编码的批次数/样本数；``dropped_*`` 是本次调用
    期间（含先清理过期项和随后溢出）丢弃的批次/样本区间。``queued_*`` 为调用后深度。
    """

    batches: int
    samples: int
    dropped_batches: int
    dropped_samples: int
    dropped_ranges: tuple[DroppedRange, ...]
    queued_batches: int
    queued_bytes: int


@dataclass(frozen=True)
class EncodedBatch:
    """一个逻辑 BATCH 的完整编码结果（含全部分片）；队列以它为原子单位。"""

    batch_id: int
    frames: tuple[bytes, ...]
    ranges: tuple[SeqRange, ...]
    sample_count: int
    source_us: int
    byte_count: int
    compressed: bool


@dataclass(frozen=True)
class _PreparedRecord:
    sample: Sample
    data: bytes


@dataclass
class _QueuedBatch:
    encoded: EncodedBatch
    enqueued_ms: int


@dataclass
class _Assembly:
    frame_seq: int
    frame_type: int
    flags: int
    frag_count: int
    source_us: int
    parts: dict[int, bytes] = field(default_factory=dict)


# ---------------------------------------------------------------------------
# 线格式底层
# ---------------------------------------------------------------------------

def _pack_frame(frame_type: int, flags: int, frag_index: int, frag_count: int,
                session_raw: bytes, source_us: int, frame_seq: int, body: bytes) -> bytes:
    """打包一个完整帧（不做配置校验；调用方保证 body 长度不超过单帧上限）。"""

    header = FRAME_HEADER.pack(
        MAGIC, VERSION, int(frame_type), int(flags), 0, int(frag_index), int(frag_count),
        session_raw, int(source_us), int(frame_seq) & FRAME_SEQ_MASK, len(body),
    )
    data = header + body
    return data + FRAME_TRAILER.pack(zlib.crc32(data) & _U32_MAX)


# ---------------------------------------------------------------------------
# 编码器（服务端 / Edge 镜像侧）
# ---------------------------------------------------------------------------

class StreamEncoder:
    """把一个镜像 session 的样本编码成 SCSF 帧，并可选地进入有界发送队列。

    直接模式（调用方自己负责发送与重试）::

        frames = encoder.start()                # 或首个 encode_batch 自动发 START
        frames = encoder.encode_batch(samples)  # 自动拆批 / 压缩 / 分片
        frames = encoder.skip(channel, n, reason="encoder_dropped")  # 未编码样本的占位
        frames = encoder.resume(decoder.resume_state())              # 重连补洞占位
        frames = encoder.heartbeat(); frames = encoder.end()

    有界队列模式（推荐用于网络发送循环）::

        report = encoder.enqueue(samples)       # 首次自动排队 START；超限丢最旧
        frames = encoder.drain(max_frames=..., max_bytes=...)  # 整批原子返回
        pressure = encoder.queue_pressure       # >= watermark 时 backpressured

    队列溢出/过期时，**整批**被丢弃并自动生成 GAP 帧（放在剩余数据之前），不会
    只丢一个分片。`resume()` 会清空待发队列并按检查点重新生成 START+GAP。
    """

    def __init__(self, session_id, *, anchor_source_us=None, anchor_epoch_ms=None,
                 max_frame_bytes=MAX_FRAME_BYTES, max_batch_samples=MAX_BATCH_SAMPLES,
                 max_batch_bytes=MAX_BATCH_BYTES, max_fragments=MAX_FRAGMENTS,
                 compress=True, compression_level=COMPRESSION_LEVEL,
                 compression_min_bytes=COMPRESSION_MIN_BYTES,
                 queue_max_batches=QUEUE_MAX_BATCHES, queue_max_bytes=QUEUE_MAX_BYTES,
                 queue_max_age_ms=QUEUE_MAX_AGE_MS,
                 clock_ms: Callable[[], int] | None = None,
                 wall_clock_ms: Callable[[], int] | None = None):
        self._session_raw = session_bytes(session_id)
        self.session_id = self._session_raw.hex()
        _check_limits(max_frame_bytes=max_frame_bytes, max_batch_samples=max_batch_samples,
                      max_batch_bytes=max_batch_bytes, max_fragments=max_fragments)
        self.max_frame_bytes = max_frame_bytes
        self.max_batch_samples = max_batch_samples
        self.max_batch_bytes = max_batch_bytes
        self.max_fragments = max_fragments
        if not isinstance(compress, bool):
            raise ValueError("compress 必须是 bool")
        _require_int(compression_level, "compression_level", 0, 9)
        _require_int(compression_min_bytes, "compression_min_bytes", 0, MAX_BATCH_BYTES_HARD)
        self.compress = compress
        self.compression_level = compression_level
        self.compression_min_bytes = compression_min_bytes

        _require_int(queue_max_batches, "queue_max_batches", 1, 1_000_000)
        _require_int(queue_max_bytes, "queue_max_bytes", 1, 1 << 31)
        if queue_max_age_ms is not None:
            _require_int(queue_max_age_ms, "queue_max_age_ms", 1, 1 << 31)
        self.queue_max_batches = queue_max_batches
        self.queue_max_bytes = queue_max_bytes
        self.queue_max_age_ms = queue_max_age_ms
        if clock_ms is not None and not callable(clock_ms):
            raise TypeError("clock_ms 必须可调用或为 None")
        if wall_clock_ms is not None and not callable(wall_clock_ms):
            raise TypeError("wall_clock_ms 必须可调用或为 None")
        self._clock_ms = clock_ms or (lambda: time.monotonic_ns() // 1_000_000)
        self._wall_clock_ms = wall_clock_ms or (lambda: time.time_ns() // 1_000_000)

        if anchor_source_us is not None:
            _require_int(anchor_source_us, "anchor_source_us", 0, _U64_MAX)
        if anchor_epoch_ms is not None:
            _require_int(anchor_epoch_ms, "anchor_epoch_ms", 0, _U64_MAX)
        self._configured_anchor_source_us = anchor_source_us
        self._configured_anchor_epoch_ms = anchor_epoch_ms

        self._anchor: TimeAnchor | None = None
        self._closed = False
        self._next_seq: dict[int, int] = {}
        self._channel_var_key: dict[int, str] = {}
        self._channel_generation: dict[int, int] = {}
        self._last_source_us: int | None = None
        self._frame_seq = 0

        self._items: deque[_QueuedBatch] = deque()
        self._control: deque[bytes] = deque()   # START / GAP（按生成顺序）
        self._queue_bytes = 0

        self.stats = EncoderStats()

    # -- 只读状态 -----------------------------------------------------------

    @property
    def started(self) -> bool:
        return self._anchor is not None

    @property
    def closed(self) -> bool:
        return self._closed

    @property
    def anchor(self) -> TimeAnchor | None:
        return self._anchor

    @property
    def next_seq(self) -> dict[int, int]:
        """各通道下一个将被分配的序号（快照）。"""

        return dict(self._next_seq)

    @property
    def queued_batches(self) -> int:
        return len(self._items)

    @property
    def queued_bytes(self) -> int:
        """已编码待发 BATCH 帧总字节数（含分片帧；不含控制帧）。"""

        return self._queue_bytes

    @property
    def queued_samples(self) -> int:
        return sum(item.encoded.sample_count for item in self._items)

    @property
    def queued_control_frames(self) -> int:
        return len(self._control)

    @property
    def queued_frames(self) -> int:
        """待发帧总数：控制帧 + 各批全部分片帧。"""

        return len(self._control) + sum(len(item.encoded.frames) for item in self._items)

    @property
    def queue_pressure(self) -> float:
        """0..1（或更高）：按批次数与字节数两者中更紧的一项计算。"""

        return max(len(self._items) / self.queue_max_batches,
                   self._queue_bytes / self.queue_max_bytes)

    @property
    def backpressured(self) -> bool:
        """是否已达到高水位（默认 80%）。调用方可据此暂缓 enqueue / 降采样。"""

        return self.queue_pressure >= BACKPRESSURE_HIGH_WATERMARK

    # -- 内部工具 -----------------------------------------------------------

    def _require_open(self):
        if self._closed:
            raise StreamClosedError("编码器已 end()，不能再写；新会话请新建 StreamEncoder")

    def _new_frame_seq(self) -> int:
        value = self._frame_seq & FRAME_SEQ_MASK
        self._frame_seq = (self._frame_seq + 1) & FRAME_SEQ_MASK
        return value

    def _note_frame(self, frame: bytes):
        self.stats.frames += 1
        self.stats.wire_bytes += len(frame)

    def _maybe_compress(self, body: bytes) -> tuple[bytes, int]:
        if (self.compress and len(body) >= self.compression_min_bytes):
            candidate = zlib.compress(body, self.compression_level)
            if len(candidate) < len(body):
                return candidate, FLAG_COMPRESSED
        return body, 0

    def _single_record_fits(self, record: bytes) -> bool:
        """在分配序号/修改状态之前判断一条记录能否在极限配置下编码。"""

        body = BATCH_COUNT.pack(1) + record
        if len(body) > self.max_batch_bytes:
            return False
        payload, _flags = self._maybe_compress(body)
        capacity = self.max_frame_bytes - FRAME_OVERHEAD
        if capacity <= 0:
            return False
        return (len(payload) + capacity - 1) // capacity <= self.max_fragments

    def _prepare_records(self, samples: Iterable[Sample]):
        """校验并预编码样本；不修改任何可见状态，失败可安全重试/丢弃。"""

        next_seq = dict(self._next_seq)
        channel_keys = dict(self._channel_var_key)
        channel_generations = dict(self._channel_generation)
        last_source = self._last_source_us
        prepared: list[_PreparedRecord] = []
        for raw in samples:
            if not isinstance(raw, Sample):
                raise TypeError("samples 只接受 Sample 实例")
            channel = raw.channel
            var_key = raw.var_key
            value_type = raw.value_type
            known_key = channel_keys.get(channel)
            if known_key is not None and known_key != var_key:
                raise ValueError(
                    f"channel {channel} 在本 session 已绑定 var_key {known_key}，不能改用 {var_key}；"
                    "请使用新的 session/channel")
            payload = _pack_value(value_type, raw.value)
            current = next_seq.get(channel)
            if raw.seq is None:
                seq = current if current is not None else 0
            else:
                seq = raw.seq
                if current is not None:
                    delta = (seq - current) & SEQ_MASK
                    if delta >= _HALF_SEQ:
                        raise ValueError(
                            f"显式 seq 不能回退：channel {channel} 期望 {current}，收到 {seq}")
            # mcu_seq 未显式给出时用镜像流 seq 代替（仅便利/测试；真实 Edge 镜像应传源序）。
            mcu_seq = raw.mcu_seq if raw.mcu_seq is not None else seq
            record = SAMPLE_RECORD.pack(
                channel, int(value_type), SAMPLE_TYPE_SIZES[value_type],
                var_key_bytes(var_key), raw.generation, mcu_seq, seq, raw.source_us,
            ) + payload
            if not self._single_record_fits(record):
                raise FrameTooLargeError(
                    f"单条样本无法装入当前上限（channel={channel}, var_key={var_key}, "
                    f"value_size={SAMPLE_TYPE_SIZES[value_type]}, max_frame_bytes={self.max_frame_bytes}, "
                    f"max_batch_bytes={self.max_batch_bytes}, max_fragments={self.max_fragments}）")
            prepared.append(_PreparedRecord(replace(raw, seq=seq, mcu_seq=mcu_seq), record))
            next_seq[channel] = (seq + 1) & SEQ_MASK
            channel_keys[channel] = var_key
            channel_generations[channel] = raw.generation
            if last_source is None or raw.source_us > last_source:
                last_source = raw.source_us
        return prepared, next_seq, channel_keys, channel_generations, last_source

    def _commit_prepared(self, prepared, next_seq, channel_keys, channel_generations, last_source):
        self._next_seq = next_seq
        self._channel_var_key = channel_keys
        self._channel_generation = channel_generations
        self._last_source_us = last_source
        return prepared

    def _ensure_started_records(self, records: list[_PreparedRecord]) -> list[bytes]:
        """若尚未锚定则建立锚点并返回 START 帧；已启动则返回空列表。"""

        if self._anchor is not None:
            return []
        if self._configured_anchor_source_us is not None:
            source_anchor = self._configured_anchor_source_us
        elif records:
            source_anchor = min(item.sample.source_us for item in records)
        else:
            source_anchor = 0
        epoch_anchor = self._configured_anchor_epoch_ms
        if epoch_anchor is None:
            epoch_anchor = self._wall_clock_ms()
        self._anchor = TimeAnchor(source_anchor, epoch_anchor)
        return [self._build_start_frame()]

    def _build_start_frame(self) -> bytes:
        if self._anchor is None:  # pragma: no cover - 内部不变量
            raise StreamStateError("尚未建立时间锚点")
        body = START_BODY.pack(self._anchor.source_anchor_us, self._anchor.epoch_anchor_ms)
        frame = _pack_frame(FRAME_START, 0, 0, 1, self._session_raw,
                            self._anchor.source_anchor_us, self._new_frame_seq(), body)
        self._note_frame(frame)
        self.stats.start_frames += 1
        return frame

    def _gap_source_us(self, source_us: int | None) -> int:
        if source_us is not None:
            _require_int(source_us, "source_us", 0, _U64_MAX)
            return source_us
        if self._last_source_us is not None:
            return self._last_source_us
        if self._anchor is not None:
            return self._anchor.source_anchor_us
        return 0

    def _build_gap_frame(self, channel: int, var_key, from_seq: int, count: int,
                         reason: str, source_us: int | None, generation: int = 0) -> bytes:
        _require_int(channel, "channel", 1, 0xFFFF)
        key = var_key_bytes(var_key)
        _require_int(generation, "generation", 0, _U32_MAX)
        _require_int(from_seq, "from_seq", 0, SEQ_MASK)
        _require_int(count, "count", 1, _HALF_SEQ - 1)
        code = GAP_REASON_CODES.get(reason)
        if code is None:
            raise ValueError(f"未知缺口原因：{reason!r}")
        body = GAP_BODY.pack(channel, code, 0, generation, key, from_seq, count)
        header_source = self._gap_source_us(source_us)
        frame = _pack_frame(FRAME_GAP, 0, 0, 1, self._session_raw,
                            header_source, self._new_frame_seq(), body)
        self._note_frame(frame)
        self.stats.gap_frames += 1
        return frame

    def _encode_group(self, group: list[_PreparedRecord]) -> list[EncodedBatch]:
        """编码一组记录；若压缩后仍超过分片/批上限，则二分并递归（最终单条必可装）。"""

        body = BATCH_COUNT.pack(len(group)) + b"".join(item.data for item in group)
        payload, flags = self._maybe_compress(body)
        capacity = self.max_frame_bytes - FRAME_OVERHEAD
        frag_count = (len(payload) + capacity - 1) // capacity
        if frag_count < 1:
            frag_count = 1
        if (len(body) > self.max_batch_bytes or len(group) > self.max_batch_samples
                or frag_count > self.max_fragments):
            if len(group) <= 1:
                raise FrameTooLargeError(
                    "单条样本超过当前 max_frame_bytes / max_batch_bytes / max_fragments 组合上限")
            mid = len(group) // 2
            return self._encode_group(group[:mid]) + self._encode_group(group[mid:])

        source_us = min(item.sample.source_us for item in group)
        channel_bounds: dict[int, list[int]] = {}
        for item in group:
            channel = item.sample.channel
            seq = item.sample.seq
            bounds = channel_bounds.get(channel)
            if bounds is None:
                # [first_stream_seq, last_stream_seq, first_generation（GAP 的源上下文提示）]
                channel_bounds[channel] = [seq, seq, item.sample.generation]
            else:
                bounds[1] = seq
        ranges = tuple(
            SeqRange(channel=channel, var_key=self._channel_var_key[channel],
                     first_seq=bounds[0], count=((bounds[1] - bounds[0]) & SEQ_MASK) + 1,
                     generation=bounds[2])
            for channel, bounds in sorted(channel_bounds.items()))
        batch_id = self._new_frame_seq()
        frames: list[bytes] = []
        for index in range(frag_count):
            chunk = payload[index * capacity:(index + 1) * capacity]
            frame = _pack_frame(FRAME_BATCH, flags, index, frag_count, self._session_raw,
                                source_us, batch_id, chunk)
            self._note_frame(frame)
            frames.append(frame)
        self.stats.batches += 1
        self.stats.samples += len(group)
        return [EncodedBatch(batch_id=batch_id, frames=tuple(frames), ranges=ranges,
                             sample_count=len(group), source_us=source_us,
                             byte_count=sum(len(frame) for frame in frames),
                             compressed=bool(flags & FLAG_COMPRESSED))]

    def _build_encoded_batches(self, records: list[_PreparedRecord]) -> list[EncodedBatch]:
        """按样本数/未压缩字节数切批，再交给 _encode_group 做压缩、分片、兜底二分。"""

        if not records:
            return []
        batches: list[EncodedBatch] = []
        current: list[_PreparedRecord] = []
        raw_size = BATCH_COUNT.size
        for item in records:
            if current and (len(current) >= self.max_batch_samples
                            or raw_size + len(item.data) > self.max_batch_bytes):
                batches.extend(self._encode_group(current))
                current = []
                raw_size = BATCH_COUNT.size
            current.append(item)
            raw_size += len(item.data)
        if current:
            batches.extend(self._encode_group(current))
        return batches

    def _clear_pending(self):
        self._items.clear()
        self._control.clear()
        self._queue_bytes = 0

    def _drop_encoded(self, encoded: EncodedBatch, reason: str,
                      dropped_ranges: list[DroppedRange]):
        """记录一次整批丢弃：计数 + 生成 GAP 帧（按通道序号升序）并排在数据前。"""

        self.stats.dropped_batches += 1
        if reason == "expired":
            self.stats.expired_batches += 1
        for rng in encoded.ranges:
            dropped_ranges.append(DroppedRange(channel=rng.channel, var_key=rng.var_key,
                                               from_seq=rng.first_seq, count=rng.count,
                                               reason=reason, generation=rng.generation))
            self.stats.dropped_samples += rng.count
            self._control.append(self._build_gap_frame(
                rng.channel, rng.var_key, rng.first_seq, rng.count, reason, None,
                generation=rng.generation))

    def _prune_expired(self, now_ms: int, dropped_ranges: list[DroppedRange]) -> int:
        if self.queue_max_age_ms is None:
            return 0
        dropped = 0
        while self._items and now_ms - self._items[0].enqueued_ms >= self.queue_max_age_ms:
            item = self._items.popleft()
            self._queue_bytes -= item.encoded.byte_count
            self._drop_encoded(item.encoded, "expired", dropped_ranges)
            dropped += 1
        return dropped

    # -- 直接模式 API -------------------------------------------------------

    def start(self, *, anchor_source_us=None, anchor_epoch_ms=None) -> list[bytes]:
        """建立/重发 START 帧。

        首次调用确定并固定锚点；之后再次调用（重连重发）必须给出相同值或省略，
        否则抛 StreamStateError。断线重连补洞请优先用 :meth:`resume`。
        """

        self._require_open()
        if anchor_source_us is not None:
            _require_int(anchor_source_us, "anchor_source_us", 0, _U64_MAX)
        if anchor_epoch_ms is not None:
            _require_int(anchor_epoch_ms, "anchor_epoch_ms", 0, _U64_MAX)
        if self._anchor is None:
            source = anchor_source_us if anchor_source_us is not None else (
                self._configured_anchor_source_us if self._configured_anchor_source_us is not None else 0)
            epoch = anchor_epoch_ms if anchor_epoch_ms is not None else (
                self._configured_anchor_epoch_ms if self._configured_anchor_epoch_ms is not None
                else self._wall_clock_ms())
            self._anchor = TimeAnchor(source, epoch)
        else:
            if (anchor_source_us is not None
                    and anchor_source_us != self._anchor.source_anchor_us):
                raise StreamStateError("同一 session 不能更换 source_anchor_us")
            if anchor_epoch_ms is not None and anchor_epoch_ms != self._anchor.epoch_anchor_ms:
                raise StreamStateError("同一 session 不能更换 epoch_anchor_ms")
        return [self._build_start_frame()]

    def encode_batch(self, samples: Iterable[Sample]) -> list[bytes]:
        """直接编码一批样本；空输入返回 ``[]``（不发 START、不分配序号）。

        非空且尚未启动时，返回的第一帧是 START。超过 max_batch_samples /
        max_batch_bytes 会自动拆成多个 BATCH；单批超过帧上限时自动压缩并按
        max_fragments 分片；仍装不下则二分拆批。编码失败（如非法值）不会修改
        已分配的序号或队列。
        """

        self._require_open()
        prepared, next_seq, channel_keys, channel_generations, last_source = self._prepare_records(samples)
        if not prepared:
            return []
        self._commit_prepared(prepared, next_seq, channel_keys, channel_generations, last_source)
        frames = self._ensure_started_records(prepared)
        for encoded in self._build_encoded_batches(prepared):
            frames.extend(encoded.frames)
        return frames

    def skip(self, channel: int, count: int, *, reason: str = "encoder_dropped",
             var_key: str | bytes | None = None, source_us: int | None = None,
             generation: int | None = None) -> list[bytes]:
        """服务端在分配序号前跳过 ``count`` 条样本：推进 next_seq 并发出 GAP 占位。

        适用于上游采样/入队前的主动丢弃（``upstream_gap`` / ``encoder_dropped``）。
        若尚未启动会先自动发 START（返回 [START, GAP]）。不要与尚未 drain 的队列
        模式混用；队列内的丢弃由 ``enqueue``/``drain`` 自动处理。
        """

        self._require_open()
        _require_int(channel, "channel", 1, 0xFFFF)
        _require_int(count, "count", 1, _HALF_SEQ - 1)
        if reason not in GAP_REASON_CODES:
            raise ValueError(f"未知缺口原因：{reason!r}")
        known = self._channel_var_key.get(channel)
        if var_key is None:
            var_key = known if known is not None else ZERO_VAR_KEY
        else:
            var_key = var_key_text(var_key)
            if known is not None and known != var_key:
                raise ValueError(f"channel {channel} 已绑定 var_key {known}，不能改用 {var_key}")
        if generation is None:
            generation = self._channel_generation.get(channel, 0)
        _require_int(generation, "generation", 0, _U32_MAX)
        if source_us is not None:
            _require_int(source_us, "source_us", 0, _U64_MAX)
        frames = self._ensure_started_records([])
        current = self._next_seq.get(channel, 0)
        frame = self._build_gap_frame(channel, var_key, current, count, reason, source_us,
                                      generation=generation)
        self._next_seq[channel] = (current + count) & SEQ_MASK
        self._channel_var_key[channel] = var_key
        self._channel_generation[channel] = generation
        frames.append(frame)
        return frames

    def gap(self, channel: int, from_seq: int, count: int, *, reason: str = "encoder_dropped",
            var_key: str | bytes | None = None, source_us: int | None = None,
            generation: int | None = None) -> list[bytes]:
        """对“已经分配过序号但不会发送”的区间发显式 GAP；不修改 next_seq。

        队列溢出/过期会自动走这条路径。若丢弃发生在序号分配之前，请用 :meth:`skip`。
        """

        self._require_open()
        _require_int(channel, "channel", 1, 0xFFFF)
        _require_int(from_seq, "from_seq", 0, SEQ_MASK)
        _require_int(count, "count", 1, _HALF_SEQ - 1)
        if reason not in GAP_REASON_CODES:
            raise ValueError(f"未知缺口原因：{reason!r}")
        if var_key is None:
            var_key = self._channel_var_key.get(channel, ZERO_VAR_KEY)
        else:
            var_key = var_key_text(var_key)
        if generation is None:
            generation = self._channel_generation.get(channel, 0)
        _require_int(generation, "generation", 0, _U32_MAX)
        if source_us is not None:
            _require_int(source_us, "source_us", 0, _U64_MAX)
        return [self._build_gap_frame(channel, var_key, from_seq, count, reason, source_us,
                                      generation=generation)]

    def resume(self, state: ResumeState | None) -> list[bytes]:
        """处理重连：按客户端 checkpoint 重发 START 并补齐每通道缺失区间。

        ``state`` 通常是 ``decoder.resume_state()``；``None`` 表示客户端没有状态
        （等同空检查点）。先校验 session 与“客户端没有超前于服务端”，校验失败抛
        :class:`ResumeMismatchError` 且**不清空**待发队列。成功后清空待发队列与旧
        GAP，返回 ``[START, GAP...]``（直接返回，不进入队列）；随后 enqueue 的新批
        从当前 next_seq 继续。缺失区间按通道号升序各发一个 GAP(reason="reconnect")。
        只报告客户端已观察过的通道；服务端知道而客户端未观察的通道不补洞。
        """

        self._require_open()
        if state is None:
            state = ResumeState(self.session_id, {})
        if not isinstance(state, ResumeState):
            raise TypeError("resume 需要 ResumeState 或 None")
        if state.session_id != self.session_id:
            raise ResumeMismatchError(
                f"session 不一致：编码器 {self.session_id}，检查点 {state.session_id}；请新建会话")
        missing: list[tuple[int, int, int, int]] = []
        for channel in sorted(state.channels):
            expected = state.channels[channel]
            current = self._next_seq.get(channel)
            if current is None:
                raise ResumeMismatchError(
                    f"检查点包含编码器从未发出过的 channel {channel}，会话状态不一致")
            delta = (current - expected) & SEQ_MASK
            if delta >= _HALF_SEQ:
                raise ResumeMismatchError(
                    f"检查点超前于服务端：channel {channel} 期望 {expected}，服务端 next_seq={current}")
            if delta:
                missing.append((channel, expected, delta,
                                self._channel_var_key.get(channel, ZERO_VAR_KEY),
                                self._channel_generation.get(channel, 0)))
        if self._anchor is None and state.channels:
            raise ResumeMismatchError("编码器尚未建立锚点/发出样本，检查点不应包含通道状态")

        self._clear_pending()
        if self._anchor is None:
            # 空检查点且尚未启动：建立锚点并返回 START。
            frames = self._ensure_started_records([])
        else:
            frames = [self._build_start_frame()]
        for channel, expected, count, var_key, generation in missing:
            frames.append(self._build_gap_frame(channel, var_key, expected, count, "reconnect", None,
                                                generation=generation))
        return frames

    def heartbeat(self, source_us: int | None = None) -> list[bytes]:
        """返回空 body 的 HEARTBEAT 帧（尚未启动时先返回 START）。"""

        self._require_open()
        if source_us is not None:
            _require_int(source_us, "source_us", 0, _U64_MAX)
        frames = self._ensure_started_records([])
        frame = _pack_frame(FRAME_HEARTBEAT, 0, 0, 1, self._session_raw,
                            self._gap_source_us(source_us), self._new_frame_seq(), b"")
        self._note_frame(frame)
        self.stats.heartbeat_frames += 1
        frames.append(frame)
        return frames

    def end(self, reason: str = "normal") -> list[bytes]:
        """发出 END 并关闭编码器；之后所有写方法抛 StreamClosedError。

        不会自动清空队列；调用方应先 drain（或自行决定丢弃）。END 不带最后 cursor。
        """

        self._require_open()
        code = END_REASON_CODES.get(reason)
        if code is None:
            raise ValueError(f"未知结束原因：{reason!r}；可用 {sorted(END_REASON_CODES)}")
        if self._anchor is None:
            raise StreamStateError("尚未 start()，不能 end()")
        frame = _pack_frame(FRAME_END, 0, 0, 1, self._session_raw,
                            self._gap_source_us(None), self._new_frame_seq(), END_BODY.pack(code))
        self._note_frame(frame)
        self.stats.end_frames += 1
        self._closed = True
        return [frame]

    # -- 有界队列模式 API ---------------------------------------------------

    def enqueue(self, samples: Iterable[Sample]) -> EnqueueResult:
        """编码并入有界队列（首次自动把 START 排在最前）。

        顺序：START（如需要）→ 之前保留的 GAP → 新过期/溢出产生的 GAP → 剩余批。
        每次调用先清理过期项，再追加新批；随后按“丢最旧整批”直到
        ``queued_batches <= queue_max_batches`` 且 ``queued_bytes <= queue_max_bytes``。
        单批大于整个队列上限时该批也会被丢弃并生成 GAP（不会死循环/超限）。空输入
        是无副作用 no-op。队列只计 BATCH 帧字节；控制帧不占配额。
        """

        self._require_open()
        prepared, next_seq, channel_keys, channel_generations, last_source = self._prepare_records(samples)
        if not prepared:
            return EnqueueResult(0, 0, 0, 0, (), len(self._items), self._queue_bytes)
        self._commit_prepared(prepared, next_seq, channel_keys, channel_generations, last_source)
        now = self._clock_ms()
        self._control.extend(self._ensure_started_records(prepared))
        before_batches = self.stats.dropped_batches
        before_samples = self.stats.dropped_samples
        dropped_ranges: list[DroppedRange] = []
        self._prune_expired(now, dropped_ranges)
        batches = self._build_encoded_batches(prepared)
        for encoded in batches:
            self._items.append(_QueuedBatch(encoded=encoded, enqueued_ms=now))
            self._queue_bytes += encoded.byte_count
        while self._items and (len(self._items) > self.queue_max_batches
                               or self._queue_bytes > self.queue_max_bytes):
            item = self._items.popleft()
            self._queue_bytes -= item.encoded.byte_count
            self._drop_encoded(item.encoded, "backpressure", dropped_ranges)
        return EnqueueResult(
            batches=len(batches), samples=len(prepared),
            dropped_batches=self.stats.dropped_batches - before_batches,
            dropped_samples=self.stats.dropped_samples - before_samples,
            dropped_ranges=tuple(dropped_ranges),
            queued_batches=len(self._items), queued_bytes=self._queue_bytes,
        )

    def prune(self) -> tuple[DroppedRange, ...]:
        """显式清理过期项并返回本次过期丢弃的区间（同时生成 GAP 排到队首）。"""

        dropped_ranges: list[DroppedRange] = []
        self._prune_expired(self._clock_ms(), dropped_ranges)
        return tuple(dropped_ranges)

    def drain(self, *, max_frames: int | None = None, max_bytes: int | None = None) -> list[bytes]:
        """按发送顺序取出发送帧：先控制帧（START/GAP），再整批 BATCH（含全部分片）。

        ``max_frames``/``max_bytes`` 是软上限：控制帧可逐帧裁剪；一个 BATCH 的
        全部分片是原子单位，若没取任何帧则至少返回一个完整控制帧或整批（可能超过
        上限），保证调用方总有进展。需要严格不超 max_bytes 时，请保证它不小于单批
        最大线长（默认上限约 64 * 16 KiB）。内部先清理过期项。
        """

        if max_frames is not None:
            _require_int(max_frames, "max_frames", 1, 1 << 30)
        if max_bytes is not None:
            _require_int(max_bytes, "max_bytes", 1, 1 << 31)
        self._prune_expired(self._clock_ms(), [])
        out: list[bytes] = []
        out_bytes = 0
        while self._control:
            frame = self._control[0]
            if max_frames is not None and len(out) >= max_frames:
                break
            if max_bytes is not None and out and out_bytes + len(frame) > max_bytes:
                break
            self._control.popleft()
            out.append(frame)
            out_bytes += len(frame)
        while self._items:
            item = self._items[0]
            frames = item.encoded.frames
            if max_frames is not None and out and len(out) + len(frames) > max_frames:
                break
            if max_bytes is not None and out and out_bytes + item.encoded.byte_count > max_bytes:
                break
            self._items.popleft()
            self._queue_bytes -= item.encoded.byte_count
            out.extend(frames)
            out_bytes += item.encoded.byte_count
        return out


# ---------------------------------------------------------------------------
# 解码器（客户端 / PC 镜像侧）
# ---------------------------------------------------------------------------

class StreamDecoder:
    """增量解析一条 SCSF 有序字节流（可跨任意 TCP/WS/HTTP 响应分片）。

    ``feed(data)`` 每次返回按线序解码出的事件列表：

    * :class:`SessionChanged`（仅切换 session 时；先于新 session 的事件）
    * :class:`FragmentLost`（多分片批未收齐即被后续帧判丢时；先于触发帧事件）
    * :class:`SessionStart` / :class:`SampleBatch` / :class:`GapPlaceholder` /
      :class:`Heartbeat` / :class:`SessionEnd`

    坏 CRC 只丢弃该声明长度的帧并计数，后续帧继续解析；magic/版本/长度域损坏时
    从下一个 ``SCSF`` magic 重新同步（可能多丢到下一个有效帧）。载荷解析失败整批
    拒绝（不会半批 emit），可用 ``stats``/``issues`` 观察。解码器假定帧按发送顺序
    到达、同一 BATCH 的分片连续且不交错；不支持 UDP 乱序/重放。

    重复/迟到样本（序号落在期望值之后半区）会被丢弃并计入 ``duplicate_samples``；
    PC 记录器无需再为正常重连去重。重连可复用同一实例（保留 seq 状态），也可新建
    ``StreamDecoder(resume_state=旧state)`` 恢复期望序号（锚点仍要等重连 START）。
    """

    def __init__(self, *, resume_state: ResumeState | None = None,
                 max_frame_bytes=MAX_FRAME_BYTES, max_batch_samples=MAX_BATCH_SAMPLES,
                 max_batch_bytes=MAX_BATCH_BYTES, max_fragments=MAX_FRAGMENTS):
        _check_limits(max_frame_bytes=max_frame_bytes, max_batch_samples=max_batch_samples,
                      max_batch_bytes=max_batch_bytes, max_fragments=max_fragments)
        self.max_frame_bytes = max_frame_bytes
        self.max_batch_samples = max_batch_samples
        self.max_batch_bytes = max_batch_bytes
        self.max_fragments = max_fragments

        self._buffer = bytearray()
        self._session_id: str | None = None
        self._anchor: TimeAnchor | None = None
        self._next_expected: dict[int, int] = {}
        self._channel_var_key: dict[int, str] = {}
        self._channel_generation: dict[int, int] = {}
        self._fragment_state: dict[int, _Assembly] = {}
        self._last_frame_seq: int | None = None
        if resume_state is not None:
            if not isinstance(resume_state, ResumeState):
                raise TypeError("resume_state 必须是 ResumeState 或 None")
            self._session_id = resume_state.session_id
            self._next_expected = dict(resume_state.channels)
        self.stats = DecoderStats()
        self.issues: list[StreamIssue] = []

    # -- 只读状态 -----------------------------------------------------------

    @property
    def session_id(self) -> str | None:
        return self._session_id

    @property
    def anchor(self) -> TimeAnchor | None:
        return self._anchor

    @property
    def buffered_bytes(self) -> int:
        return len(self._buffer)

    @property
    def inflight_fragments(self) -> int:
        return len(self._fragment_state)

    @property
    def last_frame_seq(self) -> int | None:
        return self._last_frame_seq

    def time_ms(self, source_us: int) -> int | None:
        """按当前 session 锚点估算墙钟毫秒；尚无锚点（如仅 seed 了 checkpoint）返回 None。"""

        if self._anchor is None:
            return None
        return self._anchor.to_epoch_ms(source_us)

    def resume_state(self) -> ResumeState | None:
        """当前已观察通道的检查点；尚无活动 session（或尚未收过数据/GAP）时返回 None。"""

        if self._session_id is None:
            return None
        return ResumeState(self._session_id, dict(self._next_expected))

    # -- 内部工具 -----------------------------------------------------------

    def _issue(self, kind: str, detail: str):
        if len(self.issues) >= MAX_ISSUES:
            self.issues.pop(0)
        self.issues.append(StreamIssue(kind=kind, detail=detail))

    def _payload_error(self, detail: str):
        self.stats.payload_errors += 1
        self._issue("payload", detail)

    def _retire_fragments(self, limit_seq: int, events: list[StreamEvent], *, include_equal: bool):
        """有序流假设：发现比未完成分片组更新的逻辑帧时，将更旧的未完成组判丢。"""

        if not self._fragment_state:
            return
        session_id = self._session_id or ""
        for key in sorted(self._fragment_state):
            delta = (limit_seq - key) & FRAME_SEQ_MASK
            if (0 < delta < _HALF_FRAME_SEQ) or (include_equal and delta == 0):
                asm = self._fragment_state.pop(key)
                events.append(FragmentLost(session_id=session_id, frame_seq=key,
                                           received_fragments=len(asm.parts),
                                           fragment_count=asm.frag_count))
                self.stats.incomplete_frames += 1
                self._issue("incomplete",
                            f"分片未收齐即判丢：frame_seq={key}，收到 {len(asm.parts)}/{asm.frag_count}")

    def _decompress(self, payload: bytes) -> bytes | None:
        limit = self.max_batch_bytes
        obj = zlib.decompressobj()
        chunks: list[bytes] = []
        total = 0
        remaining = payload
        try:
            while True:
                piece = obj.decompress(remaining, limit + 1 - total)
                chunks.append(piece)
                total += len(piece)
                if total > limit:
                    self._payload_error(f"解压后超过 max_batch_bytes={limit}")
                    return None
                if obj.eof:
                    if obj.unused_data:
                        self._payload_error("压缩载荷在 zlib 流结束后仍有尾随字节")
                        return None
                    break
                if obj.unconsumed_tail:
                    remaining = obj.unconsumed_tail
                    continue
                self._payload_error("压缩载荷截断或 zlib 流未正常结束")
                return None
        except zlib.error as exc:
            self._payload_error(f"zlib 解压失败：{exc}")
            return None
        return b"".join(chunks)

    def _handle_batch_payload(self, payload: bytes, flags: int, raw_sid: bytes,
                              source_us: int, frame_seq: int, events: list[StreamEvent]):
        if len(payload) > self.max_batch_bytes:
            self._payload_error(f"压缩/原始批载荷 {len(payload)} 字节超过 max_batch_bytes")
            return
        if flags & FLAG_COMPRESSED:
            body = self._decompress(payload)
            if body is None:
                return
        else:
            body = payload
        if len(body) > self.max_batch_bytes:
            self._payload_error(f"批 body {len(body)} 字节超过 max_batch_bytes")
            return
        self._parse_batch(body, raw_sid.hex(), source_us, frame_seq, events)

    def _parse_batch(self, body: bytes, session_id: str, frame_source_us: int,
                     frame_seq: int, events: list[StreamEvent]):
        """先完整校验+解码到临时列表，再统一应用序号状态（坏批不产生任何状态变更）。"""

        if len(body) < BATCH_COUNT.size:
            self._payload_error("BATCH body 短于计数域")
            return
        count = BATCH_COUNT.unpack_from(body, 0)[0]
        if count < 1 or count > self.max_batch_samples:
            self._payload_error(f"BATCH sample_count={count} 不在 [1, {self.max_batch_samples}]")
            return
        pos = BATCH_COUNT.size
        # (channel, value_type, var_key_text, generation, mcu_seq, stream_seq, source_us, value)
        parsed: list[tuple[int, SampleType, str, int, int, int, int, object]] = []
        for _ in range(count):
            if len(body) - pos < SAMPLE_RECORD_HEADER_BYTES:
                self._payload_error("BATCH 记录头被截断")
                return
            (channel, raw_type, size, raw_var_key, generation, mcu_seq, seq,
             sample_source_us) = SAMPLE_RECORD.unpack_from(body, pos)
            pos += SAMPLE_RECORD_HEADER_BYTES
            if channel == 0:
                self._payload_error("BATCH 记录 channel=0 非法")
                return
            try:
                value_type = SampleType(raw_type)
            except ValueError:
                self._payload_error(f"未知样本类型码 {raw_type}")
                return
            if size != SAMPLE_TYPE_SIZES[value_type]:
                self._payload_error(
                    f"value_size={size} 与类型 {value_type.name} 的固定大小 "
                    f"{SAMPLE_TYPE_SIZES[value_type]} 不一致")
                return
            if len(body) - pos < size:
                self._payload_error("BATCH 记录 payload 被截断")
                return
            value = _unpack_value(value_type, body[pos:pos + size])
            pos += size
            parsed.append((channel, value_type, raw_var_key.hex(), generation, mcu_seq,
                           seq, sample_source_us, value))
        if pos != len(body):
            self._payload_error(f"BATCH body 有 {len(body) - pos} 字节尾随数据")
            return

        gap_events: list[StreamEvent] = []
        emitted: list[Sample] = []
        for (channel, value_type, var_key, generation, mcu_seq, seq,
             sample_source_us, value) in parsed:
            expected = self._next_expected.get(channel)
            if expected is None:
                self._next_expected[channel] = (seq + 1) & SEQ_MASK
            else:
                delta = (seq - expected) & SEQ_MASK
                if delta == 0:
                    self._next_expected[channel] = (seq + 1) & SEQ_MASK
                elif delta < _HALF_SEQ:
                    gap_events.append(GapPlaceholder(
                        session_id=session_id, channel=channel, var_key=var_key,
                        generation=generation,
                        from_seq=expected, to_seq=(expected + delta - 1) & SEQ_MASK,
                        count=delta, reason=IMPLICIT_GAP_REASON, reason_code=0,
                        source="sequence", detected_source_us=sample_source_us))
                    self.stats.implicit_gaps += 1
                    self._next_expected[channel] = (seq + 1) & SEQ_MASK
                else:
                    # 重复 / 迟到（序号落在期望值之后半区）：不重排、不输出、不推进期望。
                    self.stats.duplicate_samples += 1
                    self._channel_var_key[channel] = var_key
                    self._channel_generation[channel] = generation
                    continue
            self._channel_var_key[channel] = var_key
            self._channel_generation[channel] = generation
            emitted.append(Sample(channel=channel, var_key=var_key, value_type=value_type,
                                  value=value, source_us=sample_source_us, seq=seq,
                                  generation=generation, mcu_seq=mcu_seq))
        events.extend(gap_events)
        if emitted:
            self.stats.batches += 1
            self.stats.samples += len(emitted)
            events.append(SampleBatch(session_id=session_id, batch_id=frame_seq,
                                      source_us=frame_source_us, samples=tuple(emitted)))

    def _handle_gap(self, body: bytes, frame_source_us: int,
                    events: list[StreamEvent]):
        if len(body) != GAP_BODY.size:
            self._payload_error(f"GAP body 长度应为 {GAP_BODY.size}，收到 {len(body)}")
            return
        channel, reason_code, reserved, generation, raw_var_key, from_seq, count = GAP_BODY.unpack(body)
        if channel == 0 or reserved != 0 or count == 0 or count >= _HALF_SEQ:
            self._payload_error(
                f"GAP 字段非法：channel={channel}, reserved={reserved}, count={count}")
            return
        session_id = self._session_id or ""
        reason = GAP_REASON_NAMES.get(reason_code, "unknown")
        known_key = self._channel_var_key.get(channel)
        # 全零 var_key 视为“未携带”；否则以帧中 key 为准并更新通道上下文。
        frame_var_key = raw_var_key.hex() if any(raw_var_key) else None
        placeholder_var_key = frame_var_key or known_key or ZERO_VAR_KEY
        if frame_var_key is not None:
            self._channel_var_key[channel] = frame_var_key
        previous_generation = self._channel_generation.get(channel)
        self._channel_generation[channel] = generation

        def placeholder(start: int, amount: int) -> GapPlaceholder:
            return GapPlaceholder(
                session_id=session_id, channel=channel, var_key=placeholder_var_key,
                generation=generation,
                from_seq=start, to_seq=(start + amount - 1) & SEQ_MASK, count=amount,
                reason=reason, reason_code=reason_code, source="explicit",
                detected_source_us=frame_source_us)

        expected = self._next_expected.get(channel)
        if expected is None:
            # 无基线：以该显式区间建立期望（之后的样本应从此区间末尾+1 继续）。
            self._next_expected[channel] = (from_seq + count) & SEQ_MASK
            events.append(placeholder(from_seq, count))
            self.stats.explicit_gaps += 1
            return
        offset = (from_seq - expected) & SEQ_MASK
        if offset == 0:
            self._next_expected[channel] = (from_seq + count) & SEQ_MASK
            events.append(placeholder(from_seq, count))
            self.stats.explicit_gaps += 1
        elif offset < _HALF_SEQ:
            # 显式区间起点晚于期望：先用隐式占位补齐未声明的前缀，再收下显式区间。
            events.append(GapPlaceholder(
                session_id=session_id, channel=channel,
                var_key=placeholder_var_key,
                generation=previous_generation if previous_generation is not None else generation,
                from_seq=expected, to_seq=(expected + offset - 1) & SEQ_MASK,
                count=offset, reason=IMPLICIT_GAP_REASON, reason_code=0,
                source="sequence", detected_source_us=frame_source_us))
            self.stats.implicit_gaps += 1
            self._next_expected[channel] = (from_seq + count) & SEQ_MASK
            events.append(placeholder(from_seq, count))
            self.stats.explicit_gaps += 1
        else:
            # 显式区间起点早于期望：去掉已覆盖的前缀；完全被覆盖则只计重复帧。
            covered = (expected - from_seq) & SEQ_MASK
            if covered >= count:
                self.stats.duplicate_gap_frames += 1
                return
            remaining = count - covered
            self._next_expected[channel] = (expected + remaining) & SEQ_MASK
            events.append(placeholder(expected, remaining))
            self.stats.explicit_gaps += 1

    def _handle_start(self, body: bytes, frame_seq: int, events: list[StreamEvent]):
        if len(body) != START_BODY.size:
            self._payload_error(f"START body 长度应为 {START_BODY.size}，收到 {len(body)}")
            return
        source_anchor_us, epoch_anchor_ms = START_BODY.unpack(body)
        anchor = TimeAnchor(source_anchor_us, epoch_anchor_ms)
        repeated = False
        if self._anchor is None:
            self._anchor = anchor
        elif self._anchor == anchor:
            repeated = True
        else:
            # 同一 session 的锚点必须稳定：保留首个锚点，避免镜像时间轴漂移。
            self.stats.anchor_conflicts += 1
            self._issue("anchor",
                        "同一 session 的 START 携带了不同锚点；保留首个锚点 "
                        f"{self._anchor.source_anchor_us}/{self._anchor.epoch_anchor_ms}")
            anchor = self._anchor
            repeated = True
        events.append(SessionStart(session_id=self._session_id or "", frame_seq=frame_seq,
                                   anchor=anchor, repeated=repeated))

    def _dispatch(self, frame_type: int, flags: int, frag_index: int, frag_count: int,
                  raw_sid: bytes, source_us: int, frame_seq: int, body: bytes,
                  events: list[StreamEvent]):
        session_id = raw_sid.hex()
        switched = self._session_id != session_id
        if switched:
            previous = self._session_id
            if self._fragment_state:
                for key in sorted(self._fragment_state):
                    asm = self._fragment_state.pop(key)
                    events.append(FragmentLost(session_id=previous or "", frame_seq=key,
                                               received_fragments=len(asm.parts),
                                               fragment_count=asm.frag_count))
                    self.stats.incomplete_frames += 1
                    self._issue("incomplete",
                                f"会话切换丢弃未完成分片：frame_seq={key}，"
                                f"收到 {len(asm.parts)}/{asm.frag_count}")
            self._session_id = session_id
            self._anchor = None
            self._next_expected.clear()
            self._channel_var_key.clear()
            self._channel_generation.clear()
            self._last_frame_seq = None
            self.stats.sessions += 1
            if previous is not None:
                self.stats.session_switches += 1
            events.append(SessionChanged(previous=previous, current=session_id, frame_seq=frame_seq))

        # 有序流：在开始新逻辑帧之前，把更旧的未完成分片组判丢。
        self._retire_fragments(frame_seq, events, include_equal=(frag_count == 1))
        self._last_frame_seq = frame_seq

        if frag_count > 1:
            # 帧头校验已保证：多分片仅用于 BATCH。
            asm = self._fragment_state.get(frame_seq)
            if asm is None:
                asm = _Assembly(frame_seq=frame_seq, frame_type=frame_type, flags=flags,
                                frag_count=frag_count, source_us=source_us)
                self._fragment_state[frame_seq] = asm
            elif (asm.frame_type, asm.flags, asm.frag_count, asm.source_us) != (
                    frame_type, flags, frag_count, source_us):
                self._fragment_state.pop(frame_seq, None)
                self.stats.fragment_errors += 1
                self._issue("fragment", f"同一 frame_seq={frame_seq} 的分片元数据不一致")
                return
            if frag_index in asm.parts:
                self.stats.fragment_errors += 1
                self._issue("fragment", f"重复分片：frame_seq={frame_seq}, index={frag_index}")
                return
            asm.parts[frag_index] = body
            self.stats.fragment_frames += 1
            if len(asm.parts) < asm.frag_count:
                return
            self._fragment_state.pop(frame_seq, None)
            assembled = b"".join(asm.parts[index] for index in range(asm.frag_count))
            self._handle_batch_payload(assembled, flags, raw_sid, source_us, frame_seq, events)
            return

        if frame_type == FRAME_START:
            self._handle_start(body, frame_seq, events)
        elif frame_type == FRAME_BATCH:
            self._handle_batch_payload(body, flags, raw_sid, source_us, frame_seq, events)
        elif frame_type == FRAME_GAP:
            self._handle_gap(body, source_us, events)
        elif frame_type == FRAME_HEARTBEAT:
            if body:
                self._payload_error(f"HEARTBEAT body 应为空，收到 {len(body)} 字节")
                return
            self.stats.heartbeats += 1
            events.append(Heartbeat(session_id=session_id, frame_seq=frame_seq, source_us=source_us))
        elif frame_type == FRAME_END:
            if len(body) != END_BODY.size:
                self._payload_error(f"END body 长度应为 {END_BODY.size}，收到 {len(body)}")
                return
            code = END_BODY.unpack(body)[0]
            self.stats.ends += 1
            events.append(SessionEnd(session_id=session_id, frame_seq=frame_seq,
                                     reason=END_REASON_NAMES.get(code, "unknown"), reason_code=code))

    # -- 公共解析入口 -------------------------------------------------------

    def feed(self, data: bytes | bytearray | memoryview) -> list[StreamEvent]:
        """喂入任意字节片段，返回本次新解出的事件（按线序）。

        支持：一帧跨多次 feed、一次 feed 多帧、帧与帧之间/前面有垃圾字节（重新
        对齐 magic）。坏 CRC 按帧头声明长度整帧丢弃；帧头版本/长度/分片域非法时
        从下一处 ``SCSF`` 重新同步。该方法不抛网络/格式异常，问题记录在
        ``stats``/``issues``；只对明显错误的调用类型（非 bytes-like）抛 TypeError。
        """

        if not isinstance(data, (bytes, bytearray, memoryview)):
            raise TypeError("feed 需要 bytes/bytearray/memoryview")
        chunk = bytes(data)
        if not chunk:
            return []
        self.stats.bytes_in += len(chunk)
        buf = self._buffer
        buf.extend(chunk)
        events: list[StreamEvent] = []
        max_payload = self.max_frame_bytes - FRAME_OVERHEAD

        def realign(keep_garbage_detail: str):
            """在缓冲区中从下一处 magic 重新对齐；找不到则丢弃到只剩 3 字节。"""
            index = buf.find(MAGIC, 1)
            if index < 0:
                keep = min(len(buf), len(MAGIC) - 1)
                dropped = len(buf) - keep
                if dropped > 0:
                    del buf[:dropped]
                    self.stats.bytes_discarded += dropped
                    self.stats.resync_events += 1
                    self._issue("resync", keep_garbage_detail)
                return
            del buf[:index]
            self.stats.bytes_discarded += index
            self.stats.resync_events += 1
            self._issue("resync", keep_garbage_detail)

        while True:
            if len(buf) < len(MAGIC):
                break
            if bytes(buf[:len(MAGIC)]) != MAGIC:
                realign("跳过非 SCSF 字节直到下一处 magic")
                continue
            if len(buf) < FRAME_HEADER_BYTES:
                break
            (_magic, version, frame_type, flags, reserved, frag_index, frag_count,
             raw_sid, source_us, frame_seq, body_len) = FRAME_HEADER.unpack_from(buf, 0)
            if (version != VERSION or body_len > max_payload
                    or frag_count < 1 or frag_count > self.max_fragments
                    or frag_index >= frag_count):
                self.stats.header_errors += 1
                self._issue("header",
                            f"帧头非法（version={version}, body_len={body_len}, "
                            f"frag_index={frag_index}, frag_count={frag_count}），重新同步")
                realign("帧头非法后重新对齐 magic")
                continue
            total = FRAME_HEADER_BYTES + body_len + FRAME_TRAILER_BYTES
            if len(buf) < total:
                break
            raw = bytes(buf[:total])
            expected_crc = FRAME_TRAILER.unpack_from(raw, total - FRAME_TRAILER_BYTES)[0]
            actual_crc = zlib.crc32(raw[:-FRAME_TRAILER_BYTES]) & _U32_MAX
            if expected_crc != actual_crc:
                del buf[:total]
                self.stats.bytes_discarded += total
                self.stats.crc_errors += 1
                self._issue("crc",
                            f"CRC 不匹配：type={frame_type}, frame_seq={frame_seq}, "
                            f"body_len={body_len}，丢弃该帧")
                continue
            del buf[:total]
            # CRC 通过后再做逻辑约束；失败仅丢此帧（长度可信），不影响后续对齐。
            if (frame_type not in FRAME_TYPES or (flags & ~KNOWN_FLAGS) != 0
                    or reserved != 0
                    or (flags & FLAG_COMPRESSED and frame_type != FRAME_BATCH)
                    or (frag_count > 1 and frame_type != FRAME_BATCH)):
                self.stats.protocol_errors += 1
                self.stats.bytes_discarded += total
                self._issue("protocol",
                            f"帧逻辑字段非法：type={frame_type}, flags={flags}, "
                            f"reserved={reserved}, frag_count={frag_count}")
                continue
            self.stats.frames_ok += 1
            body = raw[FRAME_HEADER_BYTES:total - FRAME_TRAILER_BYTES]
            self._dispatch(frame_type, flags, frag_index, frag_count, raw_sid,
                           source_us, frame_seq, body, events)
        return events
