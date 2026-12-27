"""Experimental SLIP protocol, retained for standalone compatibility.

The released UART path is serial_device.SerialTransport with transport="uart".
It shares Agent v2 COBS with USB CDC; it does not add this SLIP envelope.

STATUS: prototype only.  This module is **not** wired into the Workbench, the
device service, ``transport_caps`` or any HTTP route, and it has **not** been
validated on E18 hardware or a real UART.  The only tests live in
``tests/test_uart_transport.py`` and use an in-memory fake serial backend.

Design notes
------------

* The existing USB CDC path uses COBS frames and no CRC (``agent_protocol``).
  This module deliberately defines a separate, self-describing UART envelope
  so it can be evaluated independently.  It never calls ``wake_cdc_port`` and
  never touches DTR/RTS or RT1064-specific ports.
* Wire format (all multi-byte integers little-endian)::

      offset  size  field
      0       2     magic = A5 5A
      2       1     version = 01
      3       1     frame_type (application-defined)
      4       2     sequence (u16, wraps at 0xFFFF)
      6       2     payload length (u16, 0..max_payload)
      8       N     payload
      8+N     2     CRC-16/CCITT-FALSE over bytes [0, 8+N), little-endian

  CRC-16/CCITT-FALSE parameters: polynomial 0x1021, initial value 0xFFFF,
  refin=false, refout=false, xorout=0x0000.  Check value for ``b"123456789"``
  is 0x29B1.  The CRC covers the header and payload; it does not cover SLIP
  escaping or the trailing delimiter.
* The raw frame is SLIP-encoded: END=0xC0 terminates every frame, ESC=0xDB,
  ESC_END=0xDC, ESC_ESC=0xDD.  There are no 0x00 delimiters and no implicit
  leading END.  Empty frames (consecutive ENDs) are ignored.
* Default maximum payload is 512 bytes (raw frame <= 522 bytes, worst-case
  SLIP-encoded frame <= 1045 bytes).  Both limits are configurable.  The
  512-byte default was chosen by lead arbitration so that the existing COBS
  LOG_SET fragment (476-byte v2 payload -> 484/485-byte COBS frame including
  its trailing 0x00) and the COBS IMAGE_CHUNK frame (489 bytes) fit as link
  payloads.  Fitting is not a claim of support: image remains disabled for
  UART in this round.
* Sequence numbers are link-layer observation numbers, independent of the v2
  business frame sequence inside the payload.  This transport provides no
  ACK, retransmission, deduplication, or application-level fragmentation.
  "Send complete" means all encoded bytes were accepted by the serial backend
  within the send timeout; it is not a peer acknowledgement.
* The payload is completely opaque to this module.  The agreed integration
  (lead arbitration for this round) is that it carries the existing COBS v2
  frame **including its trailing 0x00 byte**, unchanged; the host link layer
  decodes the frame and hands ``frame.payload`` to the existing
  ``CobsDecoder``.  This prototype does not itself parse v2 or COBS.
  With the default ``max_payload=512`` even the 489-byte COBS IMAGE_CHUNK
  fits as a link payload, but image over UART is still explicitly disabled
  for this round (``AGENT_ENABLE_IMAGE=0`` on the MCU side) and is not
  advertised by ``uart_transport_caps()``.  Other frames such as LOG_SET
  (36 rules/fragment -> 484/485-byte COBS frame), LOG_EVENT (<=219 bytes) and
  GROUP_SET(32) (176 bytes) fit within 512.
* ``frame_type`` is an opaque u8 in this generic transport (0..255, default
  0) and is never interpreted here.  For the UART v2 integration agreed for
  this round, callers use ``frame_type=0`` only (one COBS v2 frame per link
  payload); the MCU profile rejects non-zero types.  Generic link tests and
  the reference vector may use other values to exercise the field/SLIP
  escaping; do not read that as the v2 profile accepting non-zero types.
* RX has a bounded queue: when full, the oldest decoded frame is dropped and
  counted as ``rx_dropped``.  TX admits at most ``tx_queue_size`` concurrent
  writers (one in the backend plus waiters); excess callers wait up to their
  send timeout and then raise ``UartSendTimeout``.
* ``state()`` returns a fresh JSON-serialisable snapshot.  All counters are
  cumulative for the lifetime of the transport instance (they survive
  open/close); the RX queue and decoder parser state are reset on each open.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import math
import struct
import threading
import time
from typing import Any, Callable, Iterable

__all__ = [
    # Wire constants
    "UART_MAGIC",
    "UART_FRAME_VERSION",
    "FRAME_HEADER_SIZE",
    "FRAME_CRC_SIZE",
    "FRAME_OVERHEAD",
    "DEFAULT_MAX_PAYLOAD",
    "DEFAULT_BAUD",
    "MAX_RAW_FRAME_SIZE",
    "MAX_ENCODED_FRAME_SIZE",
    "SLIP_END",
    "SLIP_ESC",
    "SLIP_ESC_END",
    "SLIP_ESC_ESC",
    # Framing helpers
    "UartFrame",
    "UartFrameError",
    "UartFrameTooLarge",
    "SequenceCounter",
    "crc16_ccitt_false",
    "slip_encode",
    "build_raw_frame",
    "parse_raw_frame",
    "UartFrameEncoder",
    "UartFrameDecoder",
    "max_raw_frame_size",
    "max_encoded_frame_size",
    "UART_ERROR_KEYS",
    # Transport
    "UartTransport",
    "UartTransportError",
    "UartClosedError",
    "UartOpenError",
    "UartReadError",
    "UartWriteError",
    "UartSendTimeout",
    # Advisory capability defaults (not wired into transport_caps)
    "CAP_WATCH",
    "CAP_READ_VALUE",
    "CAP_SHORT_RECORD",
    "CAP_WRITE_ACK",
    "CAP_IMAGE",
    "CAP_VOFA_HIGH_RATE",
    "CAP_LONG_RECORD",
    "CAP_LOG_FLOOD",
    "UART_BASELINE_CAPABILITIES",
    "UART_LOW_SPEED_DISABLED_CAPABILITIES",
    "UART_OPT_IN_CAPABILITIES",
    "UART_ALL_CAPABILITIES",
    "VOFA_HIGH_RATE_MIN_BAUD",
    "uart_transport_caps",
    "uart_theoretical_bytes_per_second",
]


# ---------------------------------------------------------------------------
# Wire constants
# ---------------------------------------------------------------------------

UART_MAGIC = b"\xA5\x5A"
UART_FRAME_VERSION = 1

FRAME_HEADER_SIZE = 8
FRAME_CRC_SIZE = 2
FRAME_OVERHEAD = FRAME_HEADER_SIZE + FRAME_CRC_SIZE

DEFAULT_MAX_PAYLOAD = 512
DEFAULT_BAUD = 115200

MAX_RAW_FRAME_SIZE = FRAME_OVERHEAD + DEFAULT_MAX_PAYLOAD
MAX_ENCODED_FRAME_SIZE = MAX_RAW_FRAME_SIZE * 2 + 1

SLIP_END = 0xC0
SLIP_ESC = 0xDB
SLIP_ESC_END = 0xDC
SLIP_ESC_ESC = 0xDD

_HEADER = struct.Struct("<2sBBHH")
_CRC = struct.Struct("<H")

_SEQUENCE_MAX = 0xFFFF
_FRAME_TYPE_MAX = 0xFF
_PAYLOAD_MAX = 0xFFFF

UART_ERROR_KEYS = (
    "bad_crc",
    "bad_length",
    "bad_header",
    "bad_escape",
    "too_large",
    "rx_dropped",
    "send_timeouts",
    "backpressure_timeouts",
    "write_errors",
    "read_errors",
    "open_errors",
    "close_errors",
    "last_error",
)

_READER_JOIN_TIMEOUT = 1.0


# ---------------------------------------------------------------------------
# Validation helpers
# ---------------------------------------------------------------------------


def _as_bytes(value: Any, *, name: str = "data") -> bytes:
    if isinstance(value, bytes):
        return value
    if isinstance(value, (bytearray, memoryview)):
        return bytes(value)
    raise TypeError(f"{name} must be bytes-like, not {type(value).__name__}")


def _validate_uint(name: str, value: Any, maximum: int, *, minimum: int = 0) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} must be an int, not {type(value).__name__}")
    if not minimum <= value <= maximum:
        raise ValueError(f"{name} must be in {minimum}..{maximum}, got {value}")
    return value


def _validate_max_payload(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"max_payload must be an int, not {type(value).__name__}")
    if not 0 <= value <= _PAYLOAD_MAX:
        raise ValueError(f"max_payload must be in 0..{_PAYLOAD_MAX}, got {value}")
    return value


def _validate_timeout(name: str, value: Any, *, allow_zero: bool) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{name} must be a number, not {type(value).__name__}")
    number = float(value)
    if not math.isfinite(number):
        raise ValueError(f"{name} must be finite")
    if number < 0 or (number == 0 and not allow_zero):
        qualifier = ">= 0" if allow_zero else "> 0"
        raise ValueError(f"{name} must be {qualifier}, got {value}")
    return number


def _validate_positive_int(name: str, value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} must be an int, not {type(value).__name__}")
    if value < 1:
        raise ValueError(f"{name} must be >= 1, got {value}")
    return value


def max_raw_frame_size(max_payload: int = DEFAULT_MAX_PAYLOAD) -> int:
    """Largest unescaped frame (header + payload + CRC) for ``max_payload``."""
    return FRAME_OVERHEAD + _validate_max_payload(max_payload)


def max_encoded_frame_size(max_payload: int = DEFAULT_MAX_PAYLOAD) -> int:
    """Worst-case SLIP-encoded size: every raw byte escaped, plus one END."""
    return max_raw_frame_size(max_payload) * 2 + 1


# ---------------------------------------------------------------------------
# CRC
# ---------------------------------------------------------------------------


def crc16_ccitt_false(data: bytes | bytearray | memoryview) -> int:
    """Return CRC-16/CCITT-FALSE (poly 0x1021, init 0xFFFF, no reflection).

    Reference check value: ``crc16_ccitt_false(b"123456789") == 0x29B1``.
    This is a straightforward bitwise reference implementation, not a
    throughput-optimised one.
    """
    payload = _as_bytes(data)
    crc = 0xFFFF
    for byte in payload:
        crc ^= byte << 8
        for _ in range(8):
            if crc & 0x8000:
                crc = ((crc << 1) ^ 0x1021) & 0xFFFF
            else:
                crc = (crc << 1) & 0xFFFF
    return crc


# ---------------------------------------------------------------------------
# Frames and SLIP
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class UartFrame:
    """One decoded UART link-layer frame (link sequence + opaque payload)."""

    sequence: int
    payload: bytes = b""
    frame_type: int = 0

    def __post_init__(self) -> None:
        payload = self.payload
        if isinstance(payload, (bytearray, memoryview)):
            object.__setattr__(self, "payload", bytes(payload))
        elif not isinstance(payload, bytes):
            raise TypeError(f"payload must be bytes-like, not {type(payload).__name__}")
        _validate_uint("sequence", self.sequence, _SEQUENCE_MAX)
        _validate_uint("frame_type", self.frame_type, _FRAME_TYPE_MAX)


class UartFrameError(ValueError):
    """A frame could not be encoded/decoded.

    ``reason`` is one of ``bad_crc``, ``bad_length``, ``bad_header`` or
    ``too_large`` when raised by :func:`parse_raw_frame`.
    """

    def __init__(self, message: str, *, reason: str | None = None) -> None:
        super().__init__(message)
        self.reason = reason


class UartFrameTooLarge(UartFrameError):
    """Payload or raw frame exceeds the configured maximum."""

    def __init__(self, message: str) -> None:
        super().__init__(message, reason="too_large")


class SequenceCounter:
    """Thread-safe u16 sequence allocator that wraps ``maximum`` -> 0."""

    def __init__(self, start: int = 0, *, maximum: int = _SEQUENCE_MAX) -> None:
        if isinstance(maximum, bool) or not isinstance(maximum, int):
            raise TypeError("maximum must be an int")
        if not 0 <= maximum <= _SEQUENCE_MAX:
            raise ValueError(f"maximum must be in 0..{_SEQUENCE_MAX}, got {maximum}")
        _validate_uint("start", start, maximum)
        self._maximum = maximum
        self._next = start
        self._lock = threading.Lock()

    def next(self) -> int:
        """Return the current value, then advance (wrapping to 0)."""
        with self._lock:
            value = self._next
            self._next = 0 if value >= self._maximum else value + 1
            return value

    def peek(self) -> int:
        """Return the value the next :meth:`next` call would return."""
        with self._lock:
            return self._next


def slip_encode(raw: bytes | bytearray | memoryview) -> bytes:
    """SLIP-encode ``raw`` and append exactly one trailing END delimiter."""
    data = _as_bytes(raw, name="raw")
    output = bytearray()
    for value in data:
        if value == SLIP_END:
            output += b"\xDB\xDC"
        elif value == SLIP_ESC:
            output += b"\xDB\xDD"
        else:
            output.append(value)
    output.append(SLIP_END)
    return bytes(output)


def build_raw_frame(frame: UartFrame, *, max_payload: int = DEFAULT_MAX_PAYLOAD) -> bytes:
    """Build the unescaped header + payload + CRC bytes for ``frame``."""
    if not isinstance(frame, UartFrame):
        raise TypeError("frame must be a UartFrame")
    limit = _validate_max_payload(max_payload)
    payload = frame.payload
    if len(payload) > limit:
        raise UartFrameTooLarge(
            f"payload length {len(payload)} exceeds max_payload {limit}"
        )
    body = _HEADER.pack(
        UART_MAGIC,
        UART_FRAME_VERSION,
        frame.frame_type,
        frame.sequence,
        len(payload),
    ) + payload
    return body + _CRC.pack(crc16_ccitt_false(body))


def parse_raw_frame(
    raw: bytes | bytearray | memoryview,
    *,
    max_payload: int = DEFAULT_MAX_PAYLOAD,
) -> UartFrame:
    """Strictly parse one unescaped raw frame.

    Raises :class:`UartFrameTooLarge` for over-limit payloads and
    :class:`UartFrameError` (with ``reason``) for other invalid frames.
    """
    data = _as_bytes(raw, name="raw")
    limit = _validate_max_payload(max_payload)
    if len(data) < FRAME_OVERHEAD:
        raise UartFrameError(
            f"frame too short: {len(data)} bytes, need at least {FRAME_OVERHEAD}",
            reason="bad_length",
        )
    magic, version, frame_type, sequence, payload_length = _HEADER.unpack_from(data)
    if magic != UART_MAGIC or version != UART_FRAME_VERSION:
        raise UartFrameError(
            f"bad magic {magic!r} or unsupported version {version}", reason="bad_header"
        )
    if payload_length > limit:
        raise UartFrameTooLarge(
            f"declared payload length {payload_length} exceeds max_payload {limit}"
        )
    expected = FRAME_OVERHEAD + payload_length
    if len(data) != expected:
        raise UartFrameError(
            f"declared frame length {expected} does not match actual {len(data)}",
            reason="bad_length",
        )
    (expected_crc,) = _CRC.unpack_from(data, len(data) - FRAME_CRC_SIZE)
    actual_crc = crc16_ccitt_false(data[:-FRAME_CRC_SIZE])
    if actual_crc != expected_crc:
        raise UartFrameError(
            f"CRC mismatch: frame carries 0x{expected_crc:04X}, computed 0x{actual_crc:04X}",
            reason="bad_crc",
        )
    return UartFrame(
        sequence=sequence,
        payload=bytes(data[FRAME_HEADER_SIZE : FRAME_HEADER_SIZE + payload_length]),
        frame_type=frame_type,
    )


class UartFrameEncoder:
    """Encode :class:`UartFrame` objects into wire-ready SLIP bytes."""

    def __init__(self, *, max_payload: int = DEFAULT_MAX_PAYLOAD) -> None:
        self._max_payload = _validate_max_payload(max_payload)

    @property
    def max_payload(self) -> int:
        return self._max_payload

    def encode_raw(self, frame: UartFrame) -> bytes:
        """Return the unescaped raw frame."""
        return build_raw_frame(frame, max_payload=self._max_payload)

    def encode(self, frame: UartFrame) -> bytes:
        """Return the SLIP-encoded frame including its trailing END."""
        return slip_encode(self.encode_raw(frame))


class UartFrameDecoder:
    """Incremental SLIP receiver with error counters.

    ``feed()`` accepts arbitrary byte-stream fragments and returns zero or
    more complete frames.  A frame is only emitted after its END delimiter;
    partial input is discarded by :meth:`reset` (called on transport open) or
    by a following END when invalid.  Counters are cumulative and are not
    cleared by :meth:`reset`; parse failures increment the corresponding
    error key and the frame is dropped as a whole.

    ``feed()``, ``reset()`` and ``snapshot()`` are safe to call from
    different threads.
    """

    def __init__(self, *, max_payload: int = DEFAULT_MAX_PAYLOAD) -> None:
        self._max_payload = _validate_max_payload(max_payload)
        self._max_raw = FRAME_OVERHEAD + self._max_payload
        self._lock = threading.Lock()
        self._counters: dict[str, int] = {
            "rx_bytes": 0,
            "frames": 0,
            "bad_crc": 0,
            "bad_length": 0,
            "bad_header": 0,
            "bad_escape": 0,
            "too_large": 0,
        }
        self._buffer = bytearray()
        self._escaped = False
        self._header_checked = False
        self._discard = False

    @property
    def max_payload(self) -> int:
        return self._max_payload

    def _reset_parser_locked(self) -> None:
        self._buffer.clear()
        self._escaped = False
        self._header_checked = False
        self._discard = False

    def _discard_frame_locked(self, reason: str) -> None:
        self._counters[reason] += 1
        self._buffer.clear()
        self._escaped = False
        self._header_checked = False
        self._discard = True

    def reset(self) -> None:
        """Discard any partially received frame; counters are preserved."""
        with self._lock:
            self._reset_parser_locked()

    def _finish_frame_locked(self) -> UartFrame | None:
        raw = bytes(self._buffer)
        try:
            frame = parse_raw_frame(raw, max_payload=self._max_payload)
        except UartFrameTooLarge:
            self._counters["too_large"] += 1
            return None
        except UartFrameError as exc:
            reason = exc.reason
            if reason not in ("bad_crc", "bad_length", "bad_header"):
                reason = "bad_length"
            self._counters[reason] += 1
            return None
        self._counters["frames"] += 1
        return frame

    def feed(self, data: bytes | bytearray | memoryview) -> list[UartFrame]:
        """Consume a byte-stream fragment and return any newly completed frames."""
        chunk = _as_bytes(data)
        frames: list[UartFrame] = []
        with self._lock:
            self._counters["rx_bytes"] += len(chunk)
            for value in chunk:
                if value == SLIP_END:
                    if self._discard:
                        self._reset_parser_locked()
                        continue
                    if self._escaped:
                        # A dangling ESC immediately before END is malformed.
                        self._counters["bad_escape"] += 1
                        self._reset_parser_locked()
                        continue
                    if not self._buffer:
                        # Empty frame (e.g. back-to-back ENDs) is legal and ignored.
                        self._reset_parser_locked()
                        continue
                    frame = self._finish_frame_locked()
                    if frame is not None:
                        frames.append(frame)
                    self._reset_parser_locked()
                    continue

                if self._discard:
                    continue

                if self._escaped:
                    self._escaped = False
                    if value == SLIP_ESC_END:
                        value = SLIP_END
                    elif value == SLIP_ESC_ESC:
                        value = SLIP_ESC
                    else:
                        self._counters["bad_escape"] += 1
                        self._buffer.clear()
                        self._header_checked = False
                        self._discard = True
                        continue
                elif value == SLIP_ESC:
                    self._escaped = True
                    continue

                self._buffer.append(value)

                # Reject invalid headers and oversized declarations as early as
                # possible so a bogus length cannot grow the buffer without bound.
                if not self._header_checked and len(self._buffer) >= FRAME_HEADER_SIZE:
                    magic, version, _frame_type, _sequence, payload_length = _HEADER.unpack_from(
                        self._buffer
                    )
                    if magic != UART_MAGIC or version != UART_FRAME_VERSION:
                        self._discard_frame_locked("bad_header")
                    elif payload_length > self._max_payload:
                        self._discard_frame_locked("too_large")
                    else:
                        self._header_checked = True
                if not self._discard and len(self._buffer) > self._max_raw:
                    self._discard_frame_locked("too_large")
        return frames

    def snapshot(self) -> dict[str, int]:
        """Return a copy of the cumulative receive counters."""
        with self._lock:
            return dict(self._counters)


# ---------------------------------------------------------------------------
# Transport exceptions
# ---------------------------------------------------------------------------


class UartTransportError(RuntimeError):
    """Base class for UART transport failures."""


class UartClosedError(UartTransportError):
    """The transport is not open, was closed, or was closed during an operation."""


class UartOpenError(UartTransportError):
    """The serial backend could not be opened."""


class UartReadError(UartTransportError):
    """The receive thread stopped because the backend failed."""


class UartWriteError(UartTransportError):
    """The backend rejected a write (not a timeout)."""


class UartSendTimeout(UartTransportError):
    """A write did not complete within its deadline.

    ``sent`` and ``total`` describe the encoded wire bytes that had been
    accepted by the backend when a transfer timeout occurred; both are 0 for
    a timeout while waiting for TX capacity/busy ownership.
    """

    def __init__(self, message: str, *, sent: int = 0, total: int = 0) -> None:
        super().__init__(message)
        self.sent = sent
        self.total = total


class _SendTimeout(Exception):
    def __init__(self, sent: int, total: int) -> None:
        super().__init__("send timeout")
        self.sent = sent
        self.total = total


class _ClosedDuringWrite(Exception):
    pass


def _is_timeout_error(exc: BaseException) -> bool:
    # pyserial's SerialTimeoutException is not a builtin TimeoutError and is
    # only imported lazily when the default backend is used, so identify it by
    # name as well.  Injected fakes may simply raise TimeoutError.
    return isinstance(exc, TimeoutError) or type(exc).__name__ == "SerialTimeoutException"


def _pyserial_factory(**kwargs: Any) -> Any:
    """Default backend factory; pyserial is imported lazily on first open."""
    try:
        import serial  # type: ignore[import-not-found]
    except ImportError as exc:  # pragma: no cover - depends on environment
        raise UartOpenError(
            "pyserial is required for the default UART backend; install pyserial==3.5 "
            "or inject serial_factory / serial_instance"
        ) from exc
    return serial.Serial(**kwargs)


def _quiet_close(backend: Any) -> None:
    close = getattr(backend, "close", None)
    if callable(close):
        try:
            close()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# UART transport
# ---------------------------------------------------------------------------


class UartTransport:
    """Thread-safe, prototype UART frame transport over an injectable serial object.

    ``transport`` is always ``"uart"``.  The backend is either a pyserial-like
    object supplied as ``serial_instance``, the object returned by
    ``serial_factory(**kwargs)``, or (by default) a lazily created
    ``serial.Serial``.  The factory/backend must accept/provide:

    * ``read(size) -> bytes`` (respecting the ``timeout`` given at creation),
    * ``write(bytes-like) -> int | None`` (may write partially),
    * ``in_waiting -> int`` (optional; read(1) is used when absent),
    * ``close()`` and ``is_open`` (optional; ``open()`` is called when
      ``is_open`` is explicitly false and an ``open`` method exists).

    This class never touches DTR/RTS, never calls ``reset_input_buffer`` and
    never calls ``agent_protocol.wake_cdc_port``.  Flow control and line
    settings are the backend's responsibility (default expectations: 8N1).
    """

    transport = "uart"

    def __init__(
        self,
        port: str,
        baud: int = DEFAULT_BAUD,
        *,
        serial_factory: Callable[..., Any] | None = None,
        serial_instance: Any | None = None,
        max_payload: int = DEFAULT_MAX_PAYLOAD,
        rx_queue_size: int = 256,
        tx_queue_size: int = 8,
        poll_timeout: float = 0.05,
        write_timeout: float = 0.2,
        send_timeout: float = 1.0,
        initial_sequence: int = 0,
    ) -> None:
        if not isinstance(port, str) or not port:
            raise ValueError("port must be a non-empty string")
        if isinstance(baud, bool) or not isinstance(baud, int) or baud <= 0:
            raise ValueError("baud must be a positive integer")
        if serial_factory is not None and not callable(serial_factory):
            raise TypeError("serial_factory must be callable")
        if serial_factory is not None and serial_instance is not None:
            raise ValueError("pass either serial_factory or serial_instance, not both")

        self.port = port
        self.baud = baud
        self.max_payload = _validate_max_payload(max_payload)
        self._rx_queue_size = _validate_positive_int("rx_queue_size", rx_queue_size)
        self._tx_queue_size = _validate_positive_int("tx_queue_size", tx_queue_size)
        self._poll_timeout = _validate_timeout("poll_timeout", poll_timeout, allow_zero=False)
        self._write_timeout = _validate_timeout("write_timeout", write_timeout, allow_zero=False)
        self._send_timeout = _validate_timeout("send_timeout", send_timeout, allow_zero=False)
        self._factory = serial_factory
        self._serial_instance = serial_instance
        self._sequences = SequenceCounter(initial_sequence)

        self._encoder = UartFrameEncoder(max_payload=self.max_payload)
        self._decoder = UartFrameDecoder(max_payload=self.max_payload)

        # _lock protects lifecycle state, counters, TX bookkeeping and the
        # sequence counter.  It is never held while waiting or while calling
        # a blocking backend operation.
        self._lock = threading.RLock()
        self._tx_cond = threading.Condition(self._lock)
        self._rx_cond = threading.Condition()
        self._lifecycle_lock = threading.RLock()
        self._closing = threading.Event()

        self._serial: Any | None = None
        self._backend_label: str | None = None
        self._opened = False
        self._reader_alive = False
        self._reader_thread: threading.Thread | None = None
        self._reader_error: Exception | None = None
        self._tx_active = 0
        self._tx_busy = False

        self._rx_frames: deque[UartFrame] = deque()

        self._counters: dict[str, int] = {
            "frames_tx": 0,
            "bytes_tx": 0,
            "rx_dropped": 0,
            "send_timeouts": 0,
            "backpressure_timeouts": 0,
            "write_errors": 0,
            "read_errors": 0,
            "open_errors": 0,
            "close_errors": 0,
        }
        self._last_error: str | None = None
        self._open_count = 0
        self._close_count = 0

    # -- lifecycle ---------------------------------------------------------

    def open(self) -> "UartTransport":
        """Open the backend and start the receive thread; idempotent when open."""
        with self._lifecycle_lock:
            with self._lock:
                if self._opened and self._serial is not None:
                    return self
            self._closing.clear()
            backend: Any | None = None
            thread: threading.Thread | None = None
            try:
                backend = self._create_backend_locked()
                if backend is None:
                    raise UartOpenError("serial backend factory returned None")
                loop = self._reader_loop
                thread = threading.Thread(
                    target=loop, name=f"uart-rx:{self.port}", daemon=True
                )
                # Start from a clean parse/queue state.  Counters stay cumulative.
                self._decoder.reset()
                with self._rx_cond:
                    self._rx_frames.clear()
                with self._lock:
                    self._serial = backend
                    self._opened = True
                    self._reader_alive = True
                    self._reader_error = None
                    self._last_error = None
                    self._reader_thread = thread
                    self._open_count += 1
                thread.start()
                return self
            except Exception as exc:
                if backend is not None:
                    _quiet_close(backend)
                with self._lock:
                    self._serial = None
                    self._opened = False
                    self._reader_alive = False
                    self._reader_thread = None
                    self._counters["open_errors"] += 1
                    self._last_error = f"open: {exc!r}"
                if isinstance(exc, UartOpenError):
                    raise
                raise UartOpenError(f"failed to open UART {self.port}: {exc}") from exc
            except BaseException:
                if backend is not None:
                    _quiet_close(backend)
                with self._lock:
                    self._serial = None
                    self._opened = False
                    self._reader_alive = False
                    self._reader_thread = None
                raise

    def close(self) -> None:
        """Close the backend and stop the receive thread; safe to call repeatedly.

        Waiting ``read()`` calls are woken (they raise ``UartClosedError`` once
        no already-decoded frame remains).  An in-progress ``write()`` is
        interrupted by closing the backend and raises ``UartClosedError``.
        Already-decoded frames remain readable until drained or until the next
        ``open()`` clears the queue.
        """
        with self._lifecycle_lock:
            with self._lock:
                backend = self._serial
                thread = self._reader_thread
                if not self._opened and backend is None:
                    self._closing.set()
                    return
                self._closing.set()
                self._opened = False
                self._serial = None
                self._reader_thread = None
                self._tx_cond.notify_all()
            with self._rx_cond:
                self._rx_cond.notify_all()

            close_error: Exception | None = None
            if backend is not None:
                try:
                    backend.close()
                except Exception as exc:
                    close_error = exc
            if thread is not None and thread is not threading.current_thread():
                thread.join(timeout=_READER_JOIN_TIMEOUT)

            with self._lock:
                self._close_count += 1
                if close_error is not None:
                    self._counters["close_errors"] += 1
                    self._last_error = f"close: {close_error!r}"

    def _create_backend_locked(self) -> Any:
        if self._serial_instance is not None:
            backend = self._serial_instance
            if getattr(backend, "is_open", True) is False:
                opener = getattr(backend, "open", None)
                if callable(opener):
                    opener()
            self._backend_label = "injected"
            return backend
        factory = self._factory or _pyserial_factory
        backend = factory(
            port=self.port,
            baudrate=self.baud,
            timeout=self._poll_timeout,
            write_timeout=min(self._write_timeout, self._send_timeout),
        )
        self._backend_label = "pyserial" if factory is _pyserial_factory else "injected"
        return backend

    # -- receive -----------------------------------------------------------

    def _reader_loop(self) -> None:
        try:
            while not self._closing.is_set():
                with self._lock:
                    backend = self._serial
                    if not self._opened or backend is None:
                        break
                try:
                    waiting = int(getattr(backend, "in_waiting", 0) or 0)
                except AttributeError:
                    waiting = 0
                chunk = backend.read(max(waiting, 1))
                if not chunk:
                    continue
                if isinstance(chunk, str):
                    raise TypeError("serial backend read() returned str; bytes expected")
                frames = self._decoder.feed(chunk)
                if frames:
                    self._enqueue_rx(frames)
        except Exception as exc:
            if not self._closing.is_set():
                with self._lock:
                    self._reader_error = exc
                    self._counters["read_errors"] += 1
                    self._last_error = f"read: {exc!r}"
                with self._rx_cond:
                    self._rx_cond.notify_all()
        finally:
            with self._lock:
                self._reader_alive = False
            with self._rx_cond:
                self._rx_cond.notify_all()

    def _enqueue_rx(self, frames: list[UartFrame]) -> None:
        dropped = 0
        with self._rx_cond:
            for frame in frames:
                if len(self._rx_frames) >= self._rx_queue_size:
                    self._rx_frames.popleft()
                    dropped += 1
                self._rx_frames.append(frame)
            self._rx_cond.notify_all()
        if dropped:
            with self._lock:
                self._counters["rx_dropped"] += dropped

    def read(self, timeout: float | None = None) -> UartFrame | None:
        """Return the next decoded frame, or ``None`` if ``timeout`` expires.

        ``timeout=None`` waits indefinitely.  A timeout of 0 polls without
        blocking.  Already-decoded frames are returned even after ``close()``;
        when the queue is empty, a closed transport raises ``UartClosedError``
        and a failed receive thread raises ``UartReadError``.
        """
        if timeout is None:
            deadline: float | None = None
        else:
            timeout_value = _validate_timeout("timeout", timeout, allow_zero=True)
            deadline = time.monotonic() + timeout_value

        with self._rx_cond:
            while True:
                if self._rx_frames:
                    return self._rx_frames.popleft()
                with self._lock:
                    opened = self._opened and not self._closing.is_set()
                    error = self._reader_error
                    reader_alive = self._reader_alive
                if not opened:
                    raise UartClosedError(f"UART transport {self.port} is not open")
                if error is not None:
                    raise UartReadError(
                        f"UART receive failed for {self.port}: {error!r}"
                    ) from error
                if not reader_alive:
                    raise UartReadError(
                        f"UART receive thread for {self.port} stopped unexpectedly"
                    )
                if deadline is not None:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        return None
                    self._rx_cond.wait(remaining)
                else:
                    self._rx_cond.wait()

    # -- send --------------------------------------------------------------

    def write(
        self,
        payload: bytes | bytearray | memoryview,
        *,
        frame_type: int = 0,
        sequence: int | None = None,
        timeout: float | None = None,
    ) -> UartFrame:
        """Frame ``payload`` and write every encoded byte before returning.

        Completion means the backend accepted all wire bytes, not that the
        peer acknowledged them.  ``timeout`` defaults to the transport's
        ``send_timeout`` and covers waiting for TX capacity/busy ownership as
        well as the backend transfer.  ``sequence=None`` allocates the next
        auto sequence (u16 wrap); an explicit ``sequence`` is not advanced and
        does not move the auto counter.

        Raises ``UartSendTimeout`` on timeout, ``UartClosedError`` when the
        transport is closed (including a close during the write),
        ``UartWriteError`` for other backend failures, and ``UartFrameError``
        subclasses/``TypeError``/``ValueError`` for invalid arguments.
        """
        payload_bytes = _as_bytes(payload, name="payload")
        _validate_uint("frame_type", frame_type, _FRAME_TYPE_MAX)
        if sequence is not None:
            _validate_uint("sequence", sequence, _SEQUENCE_MAX)
        if len(payload_bytes) > self.max_payload:
            raise UartFrameTooLarge(
                f"payload length {len(payload_bytes)} exceeds max_payload {self.max_payload}"
            )
        if timeout is None:
            effective_timeout = self._send_timeout
        else:
            effective_timeout = _validate_timeout("timeout", timeout, allow_zero=False)

        deadline = time.monotonic() + effective_timeout
        admitted = False
        busy = False
        try:
            with self._tx_cond:
                # Admission control: bounded number of writers in the TX path.
                while True:
                    if not self._opened or self._closing.is_set():
                        raise UartClosedError(f"UART transport {self.port} is not open")
                    if self._tx_active < self._tx_queue_size:
                        break
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        self._note_send_timeout_locked(
                            "send timeout waiting for a TX queue slot", backpressure=True
                        )
                        raise UartSendTimeout(
                            f"UART send timed out after {effective_timeout:.3f}s waiting "
                            f"for a TX slot (capacity {self._tx_queue_size})"
                        )
                    self._tx_cond.wait(remaining)
                self._tx_active += 1
                admitted = True

                # Only one writer owns the serial backend at a time.
                while True:
                    if not self._opened or self._closing.is_set():
                        raise UartClosedError(f"UART transport {self.port} is not open")
                    if not self._tx_busy:
                        break
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        self._note_send_timeout_locked(
                            "send timeout waiting for the previous writer", backpressure=True
                        )
                        raise UartSendTimeout(
                            f"UART send timed out after {effective_timeout:.3f}s waiting "
                            "for the previous writer"
                        )
                    self._tx_cond.wait(remaining)
                self._tx_busy = True
                busy = True

                backend = self._serial
                if not self._opened or backend is None:
                    raise UartClosedError(f"UART transport {self.port} is not open")
                if sequence is None:
                    chosen_sequence = self._sequences.next()
                else:
                    chosen_sequence = sequence
                frame = UartFrame(
                    sequence=chosen_sequence, payload=payload_bytes, frame_type=frame_type
                )
                wire = self._encoder.encode(frame)

            try:
                self._write_all(backend, wire, deadline)
            except _SendTimeout as exc:
                with self._lock:
                    self._counters["send_timeouts"] += 1
                    self._last_error = (
                        f"send timeout after {exc.sent}/{exc.total} wire bytes"
                    )
                raise UartSendTimeout(
                    f"UART send timed out after {effective_timeout:.3f}s "
                    f"({exc.sent}/{exc.total} wire bytes accepted)",
                    sent=exc.sent,
                    total=exc.total,
                ) from None
            except _ClosedDuringWrite:
                raise UartClosedError(
                    f"UART transport {self.port} was closed during write"
                ) from None
            except Exception as exc:
                if self._closing.is_set() or not self._opened:
                    raise UartClosedError(
                        f"UART transport {self.port} was closed during write"
                    ) from exc
                with self._lock:
                    self._counters["write_errors"] += 1
                    self._last_error = f"write: {exc!r}"
                raise UartWriteError(f"UART write failed for {self.port}: {exc}") from exc
            else:
                with self._lock:
                    self._counters["frames_tx"] += 1
                    self._counters["bytes_tx"] += len(wire)
                return frame
        finally:
            if busy or admitted:
                with self._tx_cond:
                    if busy:
                        self._tx_busy = False
                    if admitted:
                        self._tx_active -= 1
                    self._tx_cond.notify_all()

    def _note_send_timeout_locked(self, message: str, *, backpressure: bool) -> None:
        self._counters["send_timeouts"] += 1
        if backpressure:
            self._counters["backpressure_timeouts"] += 1
        self._last_error = message

    def _write_all(self, backend: Any, wire: bytes, deadline: float) -> int:
        """Write all wire bytes, tolerating partial writes and retrying timeouts."""
        total = len(wire)
        offset = 0
        while offset < total:
            if self._closing.is_set():
                raise _ClosedDuringWrite()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise _SendTimeout(offset, total)
            try:
                # Pass plain bytes (not a memoryview) so the default pyserial
                # backend and simple injected fakes both see the common type.
                written = backend.write(wire[offset:])
            except Exception as exc:
                if self._closing.is_set():
                    raise _ClosedDuringWrite() from exc
                if _is_timeout_error(exc):
                    # The backend timeout may be shorter than the overall send
                    # budget; retry until the deadline (progress is tracked by
                    # offset, so partial writes are never repeated).
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise _SendTimeout(offset, total) from None
                    time.sleep(min(0.002, remaining))
                    continue
                raise
            if written is None:
                # File-like write() convention: None means the whole buffer.
                written = total - offset
            if isinstance(written, bool) or not isinstance(written, int):
                raise TypeError("serial backend write() must return an int byte count or None")
            if written < 0 or written > total - offset:
                raise ValueError("serial backend write() returned an invalid byte count")
            offset += written
            if written == 0:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise _SendTimeout(offset, total)
                time.sleep(min(0.002, remaining))
        return offset

    # -- snapshot ----------------------------------------------------------

    def state(self) -> dict[str, Any]:
        """Return a fresh JSON-serialisable snapshot of transport state.

        Top-level keys include ``transport`` (always ``"uart"``), ``port``,
        ``baud``, ``open``/``online``, counters and ``errors``.  ``errors``
        always contains all of ``bad_crc``, ``bad_length``, ``bad_header``,
        ``bad_escape``, ``too_large``, ``rx_dropped``, ``send_timeouts``,
        ``backpressure_timeouts``, ``write_errors``, ``read_errors``,
        ``open_errors``, ``close_errors`` and ``last_error``.  Counters are
        cumulative for the transport's lifetime; the returned dicts are
        copies and may be mutated by the caller.
        """
        with self._lock:
            opened = self._opened and not self._closing.is_set()
            counters = dict(self._counters)
            reader_alive = self._reader_alive
            reader_error = self._reader_error
            last_error = self._last_error
            tx_active = self._tx_active
            tx_busy = self._tx_busy
            next_sequence = self._sequences.peek()
            open_count = self._open_count
            close_count = self._close_count
            backend_label = self._backend_label
        decoder = self._decoder.snapshot()
        with self._rx_cond:
            queue_depth = len(self._rx_frames)

        errors: dict[str, Any] = {
            "bad_crc": decoder["bad_crc"],
            "bad_length": decoder["bad_length"],
            "bad_header": decoder["bad_header"],
            "bad_escape": decoder["bad_escape"],
            "too_large": decoder["too_large"],
            "rx_dropped": counters["rx_dropped"],
            "send_timeouts": counters["send_timeouts"],
            "backpressure_timeouts": counters["backpressure_timeouts"],
            "write_errors": counters["write_errors"],
            "read_errors": counters["read_errors"],
            "open_errors": counters["open_errors"],
            "close_errors": counters["close_errors"],
            "last_error": last_error,
        }
        # Keep the public contract explicit: every documented error key is
        # always present, even before any traffic or after a clean close.
        if tuple(errors) != UART_ERROR_KEYS:  # pragma: no cover - internal guard
            raise AssertionError("UART error snapshot keys drifted from UART_ERROR_KEYS")
        return {
            "transport": self.transport,
            "port": self.port,
            "baud": self.baud,
            "open": opened,
            "online": opened and reader_alive and reader_error is None,
            "reader_alive": reader_alive,
            "backend": backend_label,
            "max_payload": self.max_payload,
            "frames_rx": decoder["frames"],
            "frames_tx": counters["frames_tx"],
            "bytes_rx": decoder["rx_bytes"],
            "bytes_tx": counters["bytes_tx"],
            "rx_queue_depth": queue_depth,
            "rx_queue_capacity": self._rx_queue_size,
            "tx_inflight": tx_active,
            "tx_capacity": self._tx_queue_size,
            "tx_busy": tx_busy,
            "next_sequence": next_sequence,
            "open_count": open_count,
            "close_count": close_count,
            "errors": errors,
        }


# ---------------------------------------------------------------------------
# Advisory capability degradation defaults (for a future transport_caps)
# ---------------------------------------------------------------------------
#
# These names/values are only a *suggestion* for a future host-side
# ``transport_caps`` model.  Nothing in Workbench, app.py or the device
# service reads them yet.  They must not be presented as negotiated firmware
# capabilities or as measured UART limits: a real rollout needs an explicit
# firmware/host handshake (for example the CRC/capability negotiation called
# out in protocol/agent-v2.txt and docs/porting/README.md) plus E18/board
# measurements.

CAP_WATCH = "watch"
CAP_READ_VALUE = "read_value"
CAP_SHORT_RECORD = "short_record"
CAP_WRITE_ACK = "write_ack"
CAP_IMAGE = "image"
CAP_VOFA_HIGH_RATE = "vofa_high_rate"
CAP_LONG_RECORD = "long_record"
CAP_LOG_FLOOD = "log_flood"

UART_BASELINE_CAPABILITIES = frozenset(
    {CAP_WATCH, CAP_READ_VALUE, CAP_SHORT_RECORD, CAP_WRITE_ACK}
)
UART_OPT_IN_CAPABILITIES = frozenset({CAP_LONG_RECORD, CAP_LOG_FLOOD})
UART_LOW_SPEED_DISABLED_CAPABILITIES = frozenset(
    {CAP_IMAGE, CAP_VOFA_HIGH_RATE, CAP_LONG_RECORD, CAP_LOG_FLOOD}
)
UART_ALL_CAPABILITIES = (
    CAP_WATCH,
    CAP_READ_VALUE,
    CAP_SHORT_RECORD,
    CAP_WRITE_ACK,
    CAP_VOFA_HIGH_RATE,
    CAP_IMAGE,
    CAP_LONG_RECORD,
    CAP_LOG_FLOOD,
)

# Advisory threshold: unverified on E18 / real UART.  Only above this baud
# does the suggested policy enable high-rate VOFA by default.
VOFA_HIGH_RATE_MIN_BAUD = 921600


def uart_transport_caps(baud: int, *, opt_in: Iterable[str] = ()) -> dict[str, bool]:
    """Suggest UART feature defaults for a future ``transport_caps`` model.

    * Basic Watch, read-value, short recording and ACKed writes are always on.
    * High-rate VOFA is off at low baud; at/above ``VOFA_HIGH_RATE_MIN_BAUD``
      it becomes enabled by default.
    * Long recording and LOG flooding are always off by default and only turn
      on when the caller explicitly names them in ``opt_in``.  Opting in at
      low baud is allowed but is the caller's explicit risk: the helper does
      not claim the link can carry the traffic.
    * Image is **not offered** for the UART fallback in this round
      (``AGENT_ENABLE_IMAGE=0`` on the MCU side), even though the 489-byte
      COBS IMAGE_CHUNK now fits the 512-byte link payload.  It stays False and
      naming it in ``opt_in`` raises ``ValueError`` rather than silently
      advertising it.

    The returned mapping is a plain JSON-serialisable ``{feature: bool}`` dict
    containing every capability key.  This is advisory only and is not wired
    into Workbench or ``transport_caps``.
    """
    if isinstance(baud, bool) or not isinstance(baud, int) or baud <= 0:
        raise ValueError("baud must be a positive integer")
    if isinstance(opt_in, str):
        raise TypeError("opt_in must be an iterable of capability names, not a single string")
    selected = set(opt_in)
    unknown = selected - set(UART_ALL_CAPABILITIES)
    if unknown:
        raise ValueError(f"unknown capability name(s): {', '.join(sorted(unknown))}")
    if CAP_IMAGE in selected:
        raise ValueError(
            "image is disabled for the UART fallback prototype (AGENT_ENABLE_IMAGE=0); "
            "image is not offered over UART in this round even though the default "
            "512-byte link payload fits the 489-byte COBS IMAGE_CHUNK"
        )

    caps = {name: name in UART_BASELINE_CAPABILITIES for name in UART_ALL_CAPABILITIES}
    if baud >= VOFA_HIGH_RATE_MIN_BAUD:
        caps[CAP_VOFA_HIGH_RATE] = True
    for name in selected & UART_OPT_IN_CAPABILITIES:
        # These features require an explicit opt-in even at high baud.
        caps[name] = True
    return caps


def uart_theoretical_bytes_per_second(baud: int) -> int:
    """Theoretical 8N1 payload ceiling in bytes/s (``baud // 10``).

    Excludes start/stop framing already accounted for by 8N1 (10 bits/byte)
    and ignores SLIP expansion, protocol headers, flow control, driver and
    OS scheduling overhead.  It is a budget ceiling, not a measured rate.
    """
    if isinstance(baud, bool) or not isinstance(baud, int) or baud <= 0:
        raise ValueError("baud must be a positive integer")
    return baud // 10
