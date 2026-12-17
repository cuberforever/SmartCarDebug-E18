"""Wire protocol helpers for the RT1064 variable Agent."""

from __future__ import annotations

from dataclasses import dataclass
import struct
import time
from typing import Any


PROTOCOL_VERSION = 1
HEADER_SIZE = 6
MAX_PAYLOAD = 16
MAX_FRAME = HEADER_SIZE + MAX_PAYLOAD

CMD_HELLO = 0
CMD_SUB_ADD = 2
CMD_SUB_DEL = 3
CMD_WRITE = 4
CMD_ACK = 5
CMD_SAMPLE = 6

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
}

COMMAND_NAMES = {
    CMD_HELLO: "HELLO",
    CMD_SUB_ADD: "SUB_ADD",
    CMD_SUB_DEL: "SUB_DEL",
    CMD_WRITE: "WRITE",
    CMD_ACK: "ACK",
    CMD_SAMPLE: "SAMPLE",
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


def build_frame(command: int, sequence: int, payload: bytes = b"") -> bytes:
    if not 0 <= command <= 0xFF:
        raise ProtocolError("command must fit in one byte")
    if not 0 <= sequence <= 0xFFFF:
        raise ProtocolError("sequence must fit in an unsigned 16-bit value")
    if len(payload) > MAX_PAYLOAD:
        raise ProtocolError("payload exceeds the first-version limit")
    raw = struct.pack("<BBHH", PROTOCOL_VERSION, command, sequence, len(payload)) + payload
    return cobs_encode(raw)


def parse_frame(raw: bytes) -> Frame | None:
    if len(raw) < HEADER_SIZE:
        return None
    version, command, sequence, payload_length = struct.unpack_from("<BBHH", raw, 0)
    if payload_length > MAX_PAYLOAD or len(raw) != HEADER_SIZE + payload_length:
        return None
    return Frame(version, command, sequence, raw[HEADER_SIZE:])
