"""Portable Agent v2 framing, capabilities and request/response layouts."""

from __future__ import annotations

from dataclasses import dataclass
from binascii import crc_hqx
import struct
import time
from typing import Any

from .target import RT1064


PROTOCOL_VERSION = 2
HEADER_SIZE = 6
V2_PAYLOAD = 480
MAX_FRAME = HEADER_SIZE + V2_PAYLOAD
UART_CRC_SIZE = 2
UART_MAX_FRAME = MAX_FRAME + UART_CRC_SIZE

CMD_HELLO = 0
CMD_WRITE = 4
CMD_ACK = 5

STATUS_OK = 0
STATUS_VERSION = 1
STATUS_COMMAND = 2
STATUS_PAYLOAD_LENGTH = 3
STATUS_ADDRESS_ZERO = 4
STATUS_ADDRESS_OVERFLOW = 5
STATUS_ADDRESS_RANGE = 6
STATUS_ALIGNMENT = 7
STATUS_LENGTH = 8
STATUS_PERIOD = 9
STATUS_SUB_FULL = 10
STATUS_SUB_UNKNOWN = 11
STATUS_SUB_EXISTS = 12
STATUS_VALUE_CHANGED = 13
STATUS_FLASH = 14
STATUS_TRIGGER_REJECTED = 15

STATUS_NAMES = {
    STATUS_OK: "OK",
    STATUS_VERSION: "VERSION",
    STATUS_COMMAND: "COMMAND",
    STATUS_PAYLOAD_LENGTH: "PAYLOAD_LENGTH",
    STATUS_ADDRESS_ZERO: "ADDRESS_ZERO",
    STATUS_ADDRESS_OVERFLOW: "ADDRESS_OVERFLOW",
    STATUS_ADDRESS_RANGE: "ADDRESS_RANGE",
    STATUS_ALIGNMENT: "ALIGNMENT",
    STATUS_LENGTH: "LENGTH",
    STATUS_PERIOD: "PERIOD",
    STATUS_SUB_FULL: "SUB_FULL",
    STATUS_SUB_UNKNOWN: "SUB_UNKNOWN",
    STATUS_SUB_EXISTS: "SUB_EXISTS",
    STATUS_VALUE_CHANGED: "保存前设备 RAM 值已变化",
    STATUS_FLASH: "Flash 存储失败",
    STATUS_TRIGGER_REJECTED: "应用未接收触发指令，或请求编号已经使用",
}

COMMAND_NAMES = {
    CMD_HELLO: "HELLO",
    CMD_WRITE: "WRITE",
    CMD_ACK: "ACK",
}


class ProtocolError(ValueError):
    """Raised when a frame cannot be built or parsed."""


def wake_cdc_port(port: Any, settle_seconds: float = 0.2) -> None:
    """Make the RT1064 CDC device start transmitting.

    The vendor driver drops every outgoing byte while its "com open" flag is
    clear, and that flag only moves on SET_CONTROL_LINE_STATE requests. Opening
    the port with DTR and RTS asserted never wakes it; dropping both lines
    together and raising them again does, reliably. Verified on COM9 against
    the E18 firmware: 3/3 fresh sessions answer HELLO after this sequence,
    while single-line toggles fail.
    """
    try:
        port.dtr = False
        port.rts = False
        time.sleep(settle_seconds)
        port.dtr = True
        port.rts = True
        time.sleep(settle_seconds)
        port.reset_input_buffer()
    except (OSError, AttributeError, ValueError):
        # A port that does not support modem lines needs no wake-up.
        pass



@dataclass(frozen=True)
class Frame:
    version: int
    command: int
    sequence: int
    payload: bytes


def cobs_encode(data: bytes) -> bytes:
    """COBS-encode data and append the zero frame delimiter."""
    output = bytearray([0])
    code_index = 0
    code = 1

    for value in data:
        if value == 0:
            output[code_index] = code
            code_index = len(output)
            output.append(0)
            code = 1
        else:
            output.append(value)
            code += 1
            if code == 0xFF:
                output[code_index] = code
                code_index = len(output)
                output.append(0)
                code = 1

    output[code_index] = code
    output.append(0)
    return bytes(output)


def cobs_decode(encoded: bytes) -> bytes | None:
    """Decode COBS data without its trailing zero delimiter."""
    output = bytearray()
    index = 0

    while index < len(encoded):
        code = encoded[index]
        index += 1
        if code == 0:
            return None
        run_length = code - 1
        if run_length > len(encoded) - index:
            return None
        output.extend(encoded[index:index + run_length])
        index += run_length
        if code != 0xFF and index < len(encoded):
            output.append(0)

    return bytes(output)


class CobsDecoder:
    """Incremental COBS decoder that resynchronizes on frame delimiters."""

    def __init__(self, max_frame: int = MAX_FRAME) -> None:
        self.max_frame = max_frame
        self.max_encoded = max_frame + (max_frame // 254) + 1
        self._encoded = bytearray()
        self._discard = False

    def feed(self, data: bytes) -> list[bytes]:
        frames: list[bytes] = []
        for value in data:
            if value == 0:
                if not self._discard and self._encoded:
                    decoded = cobs_decode(bytes(self._encoded))
                    if decoded is not None and len(decoded) <= self.max_frame:
                        frames.append(decoded)
                self._encoded.clear()
                self._discard = False
                continue

            if self._discard:
                continue
            if len(self._encoded) >= self.max_encoded:
                self._encoded.clear()
                self._discard = True
                continue
            self._encoded.append(value)
        return frames


CAPS = struct.Struct("<BBBBHHH16sQ")
CAPS_EXT = struct.Struct("<I")
STATS = struct.Struct("<11I")
STATS_FIELDS = ("control_drops", "telemetry_drops", "image_drops",
                "control_peak_bytes", "telemetry_peak_bytes", "image_peak_bytes",
                "tx_timeouts", "link_resets", "rx_overflows", "missed_sample_ticks", "max_interval_us")
CAPS_EXTENDED = 1 << 7
FEATURE_STATS = 1 << 0
FEATURE_LOG = 1 << 1
FEATURE_PARAM_FLASH = 1 << 2
FEATURE_PARAM_LIST = 1 << 3
FEATURE_TRIGGER = 1 << 4
CMD_LOG_SET, CMD_LOG_EVENT, CMD_LOG_STATS = 19, 20, 21
CMD_PERSIST = 22
CMD_PARAM_LIST, CMD_PARAM_REMOVE = 23, 24
CMD_TRIGGER = 25
TRIGGER = struct.Struct("<BI")
TRIGGER_START = 1
COMMAND_NAMES[CMD_TRIGGER] = "TRIGGER"
LOG_SET_HEADER = struct.Struct("<IHH")
LOG_RULE = struct.Struct("<IIHHB")
LOG_EVENT = struct.Struct("<IIQHB")
LOG_STATS = struct.Struct("<H6I")
LOG_CAPACITY = 48
LOG_BODY = 192
GROUP_SET = struct.Struct("<BIHB")
GROUP_SAMPLE = struct.Struct("<BIIQ")
CMD_CAPS = 8
CMD_GROUP_SET, CMD_GROUP_CLEAR, CMD_GROUP_SAMPLE = 9, 10, 11
CMD_STATS = 12
CMD_READ, CMD_READ_VALUE, CMD_PING = 13, 14, 15
CMD_CAPS_EXT = 29


def parse_param_list(payload: bytes, build_id: str, profile=RT1064, *, target=None) -> dict[int, bytes]:
    if target is None:
        target = profile
    if len(payload) < 17 or payload[:16].hex() != build_id or payload[16] > 32:
        raise ProtocolError("Flash 列表构建或条目数无效")
    entries = {}
    offset = 17
    for _ in range(payload[16]):
        if offset + 5 > len(payload):
            raise ProtocolError("Flash 列表头截断")
        address, size = struct.unpack_from("<IB", payload, offset)
        offset += 5
        end = address + size
        if (not target.allows(address, size)
                or offset + size > len(payload)
                or any(address < start + len(data) and start < end for start, data in entries.items())):
            raise ProtocolError("Flash 条目无效或重叠")
        entries[address] = payload[offset:offset + size]
        offset += size
    if offset != len(payload):
        raise ProtocolError("Flash 列表长度不匹配")
    return entries


def build_frame(command: int, sequence: int, payload: bytes = b"", *, version=PROTOCOL_VERSION) -> bytes:
    if not 0 <= command <= 0xFF:
        raise ProtocolError("command must fit in one byte")
    if not 0 <= sequence <= 0xFFFF:
        raise ProtocolError("sequence must fit in an unsigned 16-bit value")
    if version != PROTOCOL_VERSION or len(payload) > V2_PAYLOAD:
        raise ProtocolError("unsupported version or payload length")
    raw = struct.pack("<BBHH", version, command, sequence, len(payload)) + payload
    return cobs_encode(raw)


def parse_frame(raw: bytes) -> Frame | None:
    if len(raw) < HEADER_SIZE:
        return None
    version, command, sequence, payload_length = struct.unpack_from("<BBHH", raw, 0)
    if (version != PROTOCOL_VERSION or payload_length > V2_PAYLOAD
            or len(raw) != HEADER_SIZE + payload_length):
        return None
    return Frame(version, command, sequence, raw[HEADER_SIZE:])


def uart_encode(frame: bytes) -> bytes:
    """Protect exactly one delimited v2 frame on a physical 8N1 UART."""
    if not frame.endswith(b"\0") or len(frame) > MAX_FRAME + MAX_FRAME // 254 + 2:
        raise ProtocolError("UART requires a complete Agent v2 frame")
    raw = cobs_decode(frame[:-1])
    if raw is None or parse_frame(raw) is None:
        raise ProtocolError("Invalid Agent v2 UART frame")
    # CRC-16/CCITT-FALSE, little-endian trailer inside the COBS envelope.
    return cobs_encode(raw + struct.pack("<H", crc_hqx(raw, 0xffff)))


def uart_decode(raw: bytes) -> bytes | None:
    """Validate one COBS-decoded UART payload before dispatch or correlation."""
    if not HEADER_SIZE + UART_CRC_SIZE <= len(raw) <= UART_MAX_FRAME:
        return None
    body = raw[:-UART_CRC_SIZE]
    expected, = struct.unpack_from("<H", raw, len(body))
    if crc_hqx(body, 0xffff) != expected or parse_frame(body) is None:
        return None
    return body
