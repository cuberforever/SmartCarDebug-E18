"""Prototype UART fallback transport tests.

Everything here runs against an in-memory fake serial pipe (no real serial
port, no pyserial import, no E18/board, no Workbench).  The module under test
is ``smartcar_debug.uart_transport``; its framing is SLIP + an 8-byte link
header + CRC-16/CCITT-FALSE, independent of the existing USB CDC COBS layer.

Coverage: CRC check value, raw/wire layout, SLIP escaping and worst-case
bounds, arbitrary stream fragmentation, coalesced frames, empty delimiters,
bad CRC/length/header/escape, max payload/wire limits, decoder reset,
sequence wrap, capability defaults/opt-in, open/close/reopen, state snapshots,
injected serial object and factory arguments (no DTR/RTS/Cdc wake), partial
writes, send timeout, TX/RX backpressure, concurrent writers, write errors,
blocking-read wakeup and close during a blocked write.

Run with the repository's unittest convention::

    python -m unittest tests.test_uart_transport -v
"""

from __future__ import annotations

import random
import struct
import sys
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "gateway") not in sys.path:
    sys.path.insert(0, str(ROOT / "gateway"))

from smartcar_debug import uart_transport as uart  # noqa: E402
from smartcar_debug.uart_transport import (  # noqa: E402
    CAP_IMAGE,
    CAP_LOG_FLOOD,
    CAP_LONG_RECORD,
    CAP_READ_VALUE,
    CAP_SHORT_RECORD,
    CAP_VOFA_HIGH_RATE,
    CAP_WATCH,
    CAP_WRITE_ACK,
    DEFAULT_MAX_PAYLOAD,
    FRAME_HEADER_SIZE,
    FRAME_OVERHEAD,
    MAX_ENCODED_FRAME_SIZE,
    MAX_RAW_FRAME_SIZE,
    SLIP_END,
    SLIP_ESC,
    SLIP_ESC_END,
    SLIP_ESC_ESC,
    UART_ALL_CAPABILITIES,
    UART_BASELINE_CAPABILITIES,
    UART_ERROR_KEYS,
    UART_LOW_SPEED_DISABLED_CAPABILITIES,
    UartClosedError,
    UartFrame,
    UartFrameDecoder,
    UartFrameEncoder,
    UartFrameError,
    UartFrameTooLarge,
    UartOpenError,
    UartReadError,
    UartSendTimeout,
    UartTransport,
    UartWriteError,
    VOFA_HIGH_RATE_MIN_BAUD,
    SequenceCounter,
    build_raw_frame,
    crc16_ccitt_false,
    max_encoded_frame_size,
    max_raw_frame_size,
    parse_raw_frame,
    slip_encode,
    uart_theoretical_bytes_per_second,
    uart_transport_caps,
)


# ---------------------------------------------------------------------------
# In-memory fake serial / pipe
# ---------------------------------------------------------------------------


def wait_until(predicate, timeout=2.0, interval=0.005):
    """Poll ``predicate`` until truthy or ``timeout`` seconds elapse."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return bool(predicate())


class MemorySerial:
    """One blocking, thread-safe endpoint of an in-memory serial pipe.

    It mimics the small pyserial surface used by UartTransport: ``read(size)``
    with a timeout, partial ``write(data)``, ``in_waiting``, ``close()`` and
    ``open()``.  Test hooks simulate a slow/blocked transmitter, partial
    writes, permanent stalls and backend failures.  It also records any access
    to DTR/RTS/reset_input_buffer so the "no CDC wakeup" behaviour can be
    asserted.
    """

    def __init__(self, *, timeout=0.02, write_timeout=0.05):
        self.timeout = timeout
        self.write_timeout = write_timeout
        self.is_open = True
        self._closed = False
        self._rx = bytearray()
        self._rx_cond = threading.Condition()
        self._peer: "MemorySerial | None" = None

        # Wakeup/CDC instrumentation: UartTransport must never touch these.
        self._dtr = None
        self._rts = None
        self.dtr_writes = 0
        self.rts_writes = 0
        self.reset_input_buffer_calls = 0

        # Failure / timing hooks.
        self.read_failure: BaseException | None = None
        self.write_failure: BaseException | None = None
        self.write_gate: threading.Event | None = None
        self.max_write_chunk: int | None = None
        self.stall_after_bytes: int | None = None
        self.write_entries = 0
        self.write_started = threading.Event()
        self._written_total = 0
        self.open_calls = 0
        self.close_calls = 0

    # pyserial-like modem-line properties (must stay untouched).
    @property
    def dtr(self):
        return self._dtr

    @dtr.setter
    def dtr(self, value):
        self._dtr = value
        self.dtr_writes += 1

    @property
    def rts(self):
        return self._rts

    @rts.setter
    def rts(self, value):
        self._rts = value
        self.rts_writes += 1

    def reset_input_buffer(self):
        self.reset_input_buffer_calls += 1
        with self._rx_cond:
            self._rx.clear()

    def open(self):
        self.open_calls += 1
        with self._rx_cond:
            self._closed = False
            self.is_open = True
            self._rx_cond.notify_all()

    def close(self):
        self.close_calls += 1
        with self._rx_cond:
            self._closed = True
            self.is_open = False
            self._rx_cond.notify_all()

    @property
    def in_waiting(self):
        with self._rx_cond:
            return len(self._rx)

    def read(self, size=1):
        if self.read_failure is not None:
            raise self.read_failure
        if size is None or size <= 0:
            size = 1
        with self._rx_cond:
            deadline = None if self.timeout is None else time.monotonic() + self.timeout
            while not self._rx and not self._closed:
                if deadline is None:
                    self._rx_cond.wait()
                else:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        return b""
                    self._rx_cond.wait(remaining)
            if not self._rx:
                return b""
            count = min(size, len(self._rx))
            data = bytes(self._rx[:count])
            del self._rx[:count]
            return data

    def write(self, data):
        payload = bytes(data)
        self.write_entries += 1
        self.write_started.set()

        gate = self.write_gate
        if gate is not None:
            deadline = (
                None if self.write_timeout is None else time.monotonic() + self.write_timeout
            )
            while not gate.is_set():
                if self._closed:
                    raise OSError("simulated serial port closed")
                if deadline is not None:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError("simulated serial write timeout")
                    gate.wait(min(remaining, 0.005))
                else:
                    gate.wait(0.005)

        if self._closed:
            raise OSError("simulated serial port closed")
        if self.write_failure is not None:
            raise self.write_failure
        if self.stall_after_bytes is not None and self._written_total >= self.stall_after_bytes:
            raise TimeoutError("simulated stalled UART TX")

        count = len(payload)
        if self.max_write_chunk is not None:
            count = min(count, self.max_write_chunk)

        peer = self._peer
        if peer is None:
            raise OSError("simulated serial has no peer")
        with peer._rx_cond:
            if peer._closed:
                raise OSError("simulated serial peer is closed")
            peer._rx.extend(payload[:count])
            self._written_total += count
            peer._rx_cond.notify_all()
        return count


class MemoryPipe:
    """A pair of connected MemorySerial endpoints.

    ``transport_side`` is injected into UartTransport.  ``inject()`` appends
    bytes to the transport's RX path (as if the device sent them);
    ``received()`` drains bytes the transport wrote (as seen by the device).
    """

    def __init__(self, *, timeout=0.02, write_timeout=0.05):
        self.transport_side = MemorySerial(timeout=timeout, write_timeout=write_timeout)
        self.device_side = MemorySerial(timeout=timeout, write_timeout=write_timeout)
        self.transport_side._peer = self.device_side
        self.device_side._peer = self.transport_side

    def inject(self, data: bytes) -> None:
        payload = bytes(data)
        with self.transport_side._rx_cond:
            self.transport_side._rx.extend(payload)
            self.transport_side._rx_cond.notify_all()

    def received(self) -> bytes:
        with self.device_side._rx_cond:
            data = bytes(self.device_side._rx)
            self.device_side._rx.clear()
            return data


def make_transport(*, pipe=None, port="mem-uart", baud=230400, **kwargs):
    """Build a UartTransport wired to a MemoryPipe through serial_factory.

    Returns ``(transport, pipe, captured_factory_kwargs)``.  The fake endpoint
    mirrors the timeout/write_timeout that a real backend would be created
    with, so the test observes the same arguments pyserial would receive.
    """
    if pipe is None:
        pipe = MemoryPipe(timeout=0.02, write_timeout=0.05)
    captured = {}

    def factory(**options):
        captured.update(options)
        side = pipe.transport_side
        side.timeout = options["timeout"]
        side.write_timeout = options["write_timeout"]
        if not side.is_open:
            # Mimic pyserial.Serial(): constructing a fresh backend yields an
            # open port, even when the fake endpoint was closed earlier.
            side.open()
        return side

    transport = UartTransport(port, baud, serial_factory=factory, **kwargs)
    return transport, pipe, captured


ERROR_KEYS = set(UART_ERROR_KEYS)


# ---------------------------------------------------------------------------
# Framing: CRC, raw layout, SLIP, limits, sequences
# ---------------------------------------------------------------------------


class FramingTests(unittest.TestCase):
    def test_crc16_ccitt_false_reference_check(self):
        # Standard check value for CRC-16/CCITT-FALSE.
        self.assertEqual(crc16_ccitt_false(b"123456789"), 0x29B1)
        self.assertEqual(crc16_ccitt_false(b""), 0xFFFF)
        self.assertEqual(crc16_ccitt_false(bytearray(b"123456789")), 0x29B1)
        self.assertEqual(crc16_ccitt_false(memoryview(b"123456789")), 0x29B1)
        with self.assertRaises(TypeError):
            crc16_ccitt_false("123456789")  # type: ignore[arg-type]

    def test_raw_frame_layout_and_roundtrip(self):
        payload = bytes([0x00, 0xFF, 0x10, 0x7F, 0xC0, 0xDB, 0x7E])
        frame = UartFrame(sequence=0x1234, payload=payload, frame_type=0x5A)
        raw = build_raw_frame(frame)

        # Header: magic A5 5A | version 01 | frame_type | seq u16 LE | len u16 LE.
        self.assertEqual(
            raw[:FRAME_HEADER_SIZE],
            struct.pack("<2sBBHH", b"\xA5\x5A", 1, 0x5A, 0x1234, len(payload)),
        )
        self.assertEqual(len(raw), FRAME_OVERHEAD + len(payload))
        self.assertEqual(raw[FRAME_HEADER_SIZE : FRAME_HEADER_SIZE + len(payload)], payload)
        (stored_crc,) = struct.unpack("<H", raw[-2:])
        self.assertEqual(stored_crc, crc16_ccitt_false(raw[:-2]))
        # CRC is little-endian and covers header+payload, not itself.
        self.assertEqual(raw[-2:], struct.pack("<H", crc16_ccitt_false(raw[:-2])))

        self.assertEqual(parse_raw_frame(raw), frame)
        self.assertEqual(parse_raw_frame(raw, max_payload=len(payload)), frame)
        self.assertEqual(UartFrameDecoder().feed(slip_encode(raw)), [frame])

        # Empty payload is a valid frame of exactly header + CRC bytes.
        empty = UartFrame(sequence=0, payload=b"", frame_type=0)
        empty_raw = build_raw_frame(empty)
        self.assertEqual(len(empty_raw), FRAME_OVERHEAD)
        self.assertEqual(parse_raw_frame(empty_raw), empty)
        self.assertEqual(UartFrameDecoder().feed(slip_encode(empty_raw)), [empty])

    def test_slip_encoding_roundtrip_and_wire_bounds(self):
        payload = bytes([0xC0, 0xDB, 0xDC, 0xDD, 0x00, 0xC0, 0xDB, 0x7E])
        frame = UartFrame(sequence=7, payload=payload, frame_type=3)
        encoder = UartFrameEncoder(max_payload=32)
        wire = encoder.encode(frame)

        self.assertEqual(wire[-1], SLIP_END)
        # Only the trailing delimiter is a raw 0xC0 byte.
        self.assertEqual(wire.count(bytes([SLIP_END])), 1)
        self.assertIn(bytes([SLIP_ESC, SLIP_ESC_END]), wire)
        self.assertIn(bytes([SLIP_ESC, SLIP_ESC_ESC]), wire)
        self.assertEqual(UartFrameDecoder(max_payload=32).feed(wire), [frame])

        # Worst case: a max-size all-END payload.  Every raw byte is escaped
        # and exactly one trailing END is appended.
        all_end = UartFrame(sequence=0xFFFF, payload=b"\xC0" * 32, frame_type=0xFF)
        worst = encoder.encode(all_end)
        self.assertLessEqual(len(worst), max_encoded_frame_size(32))
        self.assertEqual(max_encoded_frame_size(32), 2 * max_raw_frame_size(32) + 1)
        # Every one of the 32 payload bytes gains one ESC byte; header/CRC
        # bytes are not assumed to be special.
        self.assertEqual(len(worst), len(encoder.encode_raw(all_end)) + 32 + 1)
        self.assertEqual(UartFrameDecoder(max_payload=32).feed(worst), [all_end])

        # Defaults documented for this prototype.
        self.assertEqual(DEFAULT_MAX_PAYLOAD, 512)
        self.assertEqual(MAX_RAW_FRAME_SIZE, 522)
        self.assertEqual(MAX_ENCODED_FRAME_SIZE, 1045)
        default_worst = UartFrameEncoder().encode(
            UartFrame(sequence=0, payload=b"\xC0" * DEFAULT_MAX_PAYLOAD, frame_type=0)
        )
        self.assertLessEqual(len(default_worst), MAX_ENCODED_FRAME_SIZE)

    def test_frame_field_validation(self):
        self.assertEqual(
            UartFrame(sequence=1, payload=bytearray(b"ab"), frame_type=7).payload, b"ab"
        )
        self.assertIsInstance(
            UartFrame(sequence=1, payload=bytearray(b"ab"), frame_type=7).payload, bytes
        )
        bad_frames = [
            dict(sequence=0x10000),
            dict(sequence=-1),
            dict(sequence=True),
            dict(sequence=1.5),
            dict(sequence=0, payload="text"),
            dict(sequence=0, payload=[1, 2]),
            dict(sequence=0, frame_type=256),
            dict(sequence=0, frame_type=-1),
            dict(sequence=0, frame_type="0"),
        ]
        for kwargs in bad_frames:
            with self.subTest(kwargs=kwargs):
                with self.assertRaises((TypeError, ValueError)):
                    UartFrame(**kwargs)

    def test_encoder_enforces_configurable_max_payload(self):
        encoder = UartFrameEncoder(max_payload=8)
        decoder = UartFrameDecoder(max_payload=8)
        self.assertEqual(encoder.max_payload, 8)
        self.assertEqual(decoder.max_payload, 8)
        self.assertEqual(max_raw_frame_size(8), FRAME_OVERHEAD + 8)
        self.assertEqual(max_encoded_frame_size(8), 2 * (FRAME_OVERHEAD + 8) + 1)

        at_limit = UartFrame(sequence=1, payload=b"x" * 8, frame_type=0)
        self.assertEqual(decoder.feed(encoder.encode(at_limit)), [at_limit])

        with self.assertRaises(UartFrameTooLarge) as ctx:
            encoder.encode(UartFrame(sequence=1, payload=b"x" * 9, frame_type=0))
        self.assertIsInstance(ctx.exception, UartFrameError)
        self.assertIsInstance(ctx.exception, ValueError)
        self.assertEqual(ctx.exception.reason, "too_large")

        with self.assertRaises(UartFrameTooLarge):
            build_raw_frame(UartFrame(sequence=1, payload=b"x" * 9), max_payload=8)
        with self.assertRaises(TypeError):
            build_raw_frame(b"not-a-frame")  # type: ignore[arg-type]

    def test_parse_raw_frame_error_reasons(self):
        frame = UartFrame(sequence=0x0102, payload=b"abc", frame_type=4)
        raw = build_raw_frame(frame)

        def reason_of(data, **kwargs):
            with self.assertRaises(UartFrameError) as ctx:
                parse_raw_frame(data, **kwargs)
            return ctx.exception.reason

        bad_magic = bytearray(raw)
        bad_magic[0] ^= 0xFF
        self.assertEqual(reason_of(bytes(bad_magic)), "bad_header")

        bad_version = bytearray(raw)
        bad_version[2] = 2
        self.assertEqual(reason_of(bytes(bad_version)), "bad_header")

        self.assertEqual(reason_of(raw[:9]), "bad_length")
        self.assertEqual(reason_of(raw[:-1]), "bad_length")
        self.assertEqual(reason_of(raw + b"\x00"), "bad_length")
        self.assertEqual(reason_of(b""), "bad_length")

        bad_crc = bytearray(raw)
        bad_crc[-1] ^= 0x01
        self.assertEqual(reason_of(bytes(bad_crc)), "bad_crc")

        bad_payload = bytearray(raw)
        bad_payload[FRAME_HEADER_SIZE + 1] ^= 0x01
        self.assertEqual(reason_of(bytes(bad_payload)), "bad_crc")

        with self.assertRaises(UartFrameTooLarge) as ctx:
            parse_raw_frame(raw, max_payload=2)
        self.assertEqual(ctx.exception.reason, "too_large")

    def test_sequence_counter_wraps(self):
        counter = SequenceCounter(start=0xFFFE)
        self.assertEqual(counter.peek(), 0xFFFE)
        self.assertEqual([counter.next() for _ in range(5)], [0xFFFE, 0xFFFF, 0, 1, 2])
        self.assertEqual(counter.peek(), 3)

        self.assertEqual(SequenceCounter(start=0).next(), 0)
        wrap_at_max = SequenceCounter(start=3, maximum=3)
        self.assertEqual([wrap_at_max.next() for _ in range(3)], [3, 0, 1])

        for start in (-1, 0x10000):
            with self.assertRaises(ValueError):
                SequenceCounter(start=start)
        with self.assertRaises(TypeError):
            SequenceCounter(start=True)
        with self.assertRaises(ValueError):
            SequenceCounter(start=1, maximum=0x10000)
        with self.assertRaises(ValueError):
            SequenceCounter(start=3, maximum=2)

    def test_sequence_counter_is_thread_safe(self):
        counter = SequenceCounter(start=0xFFFE)
        results = []
        lock = threading.Lock()

        def worker():
            local = [counter.next() for _ in range(100)]
            with lock:
                results.extend(local)

        threads = [threading.Thread(target=worker, daemon=True) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(3.0)
            self.assertFalse(thread.is_alive())
        self.assertEqual(
            sorted(results), list(range(398)) + [0xFFFE, 0xFFFF]
        )
        self.assertEqual(counter.peek(), 398)


# ---------------------------------------------------------------------------
# Decoder: fragmentation, coalescing, corrupt input, limits, reset
# ---------------------------------------------------------------------------


class DecoderTests(unittest.TestCase):
    def test_decoder_handles_byte_by_byte_and_arbitrary_chunks(self):
        encoder = UartFrameEncoder(max_payload=64)
        frames = [
            UartFrame(0, b"", 0),
            UartFrame(1, bytes([0x00, 0xC0, 0xDB, 0xDC, 0xDD]), 1),
            UartFrame(2, b"plain payload", 2),
            UartFrame(0xFFFF, bytes(range(64)), 0xFF),
        ]
        stream = b"".join(encoder.encode(frame) for frame in frames)

        for chunk_size in (1, 2, 3, 5, 7, 16, len(stream)):
            with self.subTest(chunk_size=chunk_size):
                decoder = UartFrameDecoder(max_payload=64)
                output = []
                for offset in range(0, len(stream), chunk_size):
                    output.extend(decoder.feed(stream[offset : offset + chunk_size]))
                self.assertEqual(output, frames)
                snapshot = decoder.snapshot()
                self.assertEqual(snapshot["rx_bytes"], len(stream))
                self.assertEqual(snapshot["frames"], len(frames))
                for key in ("bad_crc", "bad_length", "bad_header", "bad_escape", "too_large"):
                    self.assertEqual(snapshot[key], 0, key)

    def test_decoder_coalesced_frames_and_empty_delimiters(self):
        encoder = UartFrameEncoder()
        frames = [
            UartFrame(10, b"alpha\x00\xC0", 1),
            UartFrame(11, b"", 0),
            UartFrame(12, bytes([0xDB, 0xDC, 0xDD]), 2),
        ]
        wire = b"".join(encoder.encode(frame) for frame in frames)
        # Leading/interleaved/trailing empty frames (consecutive ENDs) are legal.
        stream = b"\xC0\xC0" + wire + b"\xC0\xC0\xC0"
        decoder = UartFrameDecoder()
        self.assertEqual(decoder.feed(stream), frames)
        snapshot = decoder.snapshot()
        self.assertEqual(snapshot["frames"], 3)
        self.assertEqual(snapshot["rx_bytes"], len(stream))
        for key in ("bad_crc", "bad_length", "bad_header", "bad_escape", "too_large"):
            self.assertEqual(snapshot[key], 0, key)

        # Random chunk boundaries (including zero-length feeds) must not matter.
        rng = random.Random(20261216)
        decoder = UartFrameDecoder()
        output = []
        position = 0
        while position < len(stream):
            if rng.random() < 0.2:
                output.extend(decoder.feed(b""))
            size = rng.randint(1, 9)
            output.extend(decoder.feed(stream[position : position + size]))
            position += size
        self.assertEqual(output, frames)
        self.assertEqual(decoder.snapshot()["frames"], 3)

    def test_decoder_drops_bad_crc_and_recovers(self):
        encoder = UartFrameEncoder()
        good_one = UartFrame(1, b"good-one", 1)
        good_two = UartFrame(2, b"good-two", 2)
        bad_wire = bytearray(encoder.encode(UartFrame(3, b"bad-frame", 3)))
        # First payload byte sits at wire offset 8 ('b'); flip one bit.  The
        # replacement ('c') is not a SLIP special byte, so only CRC fails.
        bad_wire[FRAME_HEADER_SIZE] ^= 0x01
        decoder = UartFrameDecoder()
        output = decoder.feed(
            encoder.encode(good_one) + bytes(bad_wire) + encoder.encode(good_two)
        )
        self.assertEqual(output, [good_one, good_two])
        snapshot = decoder.snapshot()
        self.assertEqual(snapshot["frames"], 2)
        self.assertEqual(snapshot["bad_crc"], 1)
        self.assertEqual(snapshot["bad_length"], 0)
        self.assertEqual(snapshot["bad_header"], 0)
        self.assertEqual(snapshot["bad_escape"], 0)
        self.assertEqual(snapshot["too_large"], 0)

        # A bad CRC must not emit a partially parsed frame even if it is the
        # only input; decoding continues cleanly afterwards.
        decoder = UartFrameDecoder()
        self.assertEqual(decoder.feed(bytes(bad_wire)), [])
        self.assertEqual(decoder.snapshot()["bad_crc"], 1)
        self.assertEqual(decoder.feed(encoder.encode(good_two)), [good_two])

    def test_decoder_counts_bad_length_and_recovers(self):
        encoder = UartFrameEncoder(max_payload=32)
        decoder = UartFrameDecoder(max_payload=32)
        good = UartFrame(9, b"ok", 0)
        good_wire = encoder.encode(good)

        # (a) Raw body shorter than the fixed header + CRC.
        decoder.feed(b"\xA5\x5A\x01\x00\xC0")
        self.assertEqual(decoder.snapshot()["bad_length"], 1)

        # (b) Declared payload length (2) disagrees with the 3 payload bytes.
        mismatch = bytearray(encoder.encode_raw(UartFrame(4, b"abc", 1)))
        mismatch[6:8] = struct.pack("<H", 2)
        decoder.feed(slip_encode(bytes(mismatch)))
        self.assertEqual(decoder.snapshot()["bad_length"], 2)

        # (c) One extra byte after an otherwise valid raw frame.
        decoder.feed(slip_encode(encoder.encode_raw(UartFrame(5, b"xy", 0)) + b"Z"))
        self.assertEqual(decoder.snapshot()["bad_length"], 3)

        self.assertEqual(decoder.feed(good_wire), [good])
        snapshot = decoder.snapshot()
        self.assertEqual(snapshot["frames"], 1)
        self.assertEqual(snapshot["bad_length"], 3)
        self.assertEqual(snapshot["bad_crc"], 0)
        self.assertEqual(snapshot["bad_header"], 0)

    def test_decoder_counts_bad_header_escape_and_recovers(self):
        encoder = UartFrameEncoder()
        decoder = UartFrameDecoder()
        good = UartFrame(5, b"ok", 0)
        good_wire = encoder.encode(good)

        # Wrong magic: rejected as soon as the 8-byte header is complete.
        bad_magic = bytearray(build_raw_frame(UartFrame(1, b"abc", 0)))
        bad_magic[0] = 0x00
        bad_magic[1] = 0x00
        decoder.feed(slip_encode(bytes(bad_magic)))

        # Illegal escape payload (ESC followed by something other than DC/DD).
        decoder.feed(b"\x11\xDB\x01\xC0")

        # Dangling ESC immediately before END.
        decoder.feed(b"\xA5\x5A\x01\x00\xDB\xC0")

        self.assertEqual(decoder.feed(good_wire), [good])
        snapshot = decoder.snapshot()
        self.assertEqual(snapshot["bad_header"], 1)
        self.assertEqual(snapshot["bad_escape"], 2)
        self.assertEqual(snapshot["frames"], 1)
        self.assertEqual(snapshot["bad_crc"], 0)
        self.assertEqual(snapshot["bad_length"], 0)
        self.assertEqual(snapshot["too_large"], 0)

    def test_decoder_enforces_max_payload_and_wire_bound(self):
        encoder = UartFrameEncoder(max_payload=16)
        decoder = UartFrameDecoder(max_payload=16)

        # Exactly max_payload (with every payload byte escaped) is accepted.
        at_limit = UartFrame(0xFFFF, b"\xC0" * 16, 0xFF)
        self.assertEqual(decoder.feed(encoder.encode(at_limit)), [at_limit])

        # Declared payload 17 > max_payload: rejected at header time, never
        # grows the buffer, and counts as too_large (not bad_crc/bad_length).
        declared_too_big = (
            struct.pack("<2sBBHH", b"\xA5\x5A", 1, 0, 1, 17) + b"x" * 17 + b"\x00\x00"
        )
        self.assertEqual(decoder.feed(slip_encode(declared_too_big)), [])
        snapshot = decoder.snapshot()
        self.assertEqual(snapshot["too_large"], 1)
        self.assertEqual(snapshot["frames"], 1)

        # Valid header (payload_len=16) but the buffer exceeds the 26-byte raw
        # limit before END: rejected as too_large at the limit, not buffered.
        overlong = encoder.encode_raw(UartFrame(2, b"y" * 16, 0)) + b"extra"
        self.assertEqual(decoder.feed(slip_encode(overlong)), [])
        snapshot = decoder.snapshot()
        self.assertEqual(snapshot["too_large"], 2)
        self.assertEqual(snapshot["bad_length"], 0)
        self.assertEqual(snapshot["bad_crc"], 0)

        # The stream remains usable after both over-limit frames.
        recovered = UartFrame(3, b"z" * 16, 1)
        self.assertEqual(decoder.feed(encoder.encode(recovered)), [recovered])
        snapshot = decoder.snapshot()
        self.assertEqual(snapshot["frames"], 2)
        self.assertEqual(snapshot["too_large"], 2)
        self.assertEqual(snapshot["bad_header"], 0)
        self.assertEqual(snapshot["bad_escape"], 0)

    def test_decoder_reset_discards_partial_frame_and_keeps_counters(self):
        encoder = UartFrameEncoder()
        decoder = UartFrameDecoder()
        frame = UartFrame(7, b"\x00\xC0payload", 2)
        wire = encoder.encode(frame)
        decoder.feed(wire[:-1])  # everything except the END delimiter
        decoder.reset()
        # The trailing END now closes an empty buffer and must not emit.
        self.assertEqual(decoder.feed(b"\xC0"), [])
        self.assertEqual(decoder.snapshot()["frames"], 0)
        # A fresh full frame still decodes; counters include all fed bytes.
        self.assertEqual(decoder.feed(wire), [frame])
        snapshot = decoder.snapshot()
        self.assertEqual(snapshot["frames"], 1)
        self.assertEqual(snapshot["rx_bytes"], (len(wire) - 1) + 1 + len(wire))
        self.assertEqual(snapshot["bad_crc"], 0)
        # snapshot() returns an independent copy.
        snapshot["bad_crc"] = 123
        snapshot["frames"] = 99
        self.assertEqual(decoder.snapshot()["bad_crc"], 0)
        self.assertEqual(decoder.snapshot()["frames"], 1)


# ---------------------------------------------------------------------------
# Advisory capability degradation interface
# ---------------------------------------------------------------------------


class CapabilityTests(unittest.TestCase):
    def test_low_speed_defaults_disable_heavy_features(self):
        caps = uart_transport_caps(115200)
        self.assertEqual(tuple(caps), UART_ALL_CAPABILITIES)
        for name in (CAP_WATCH, CAP_READ_VALUE, CAP_SHORT_RECORD, CAP_WRITE_ACK):
            self.assertTrue(caps[name], name)
        for name in (CAP_IMAGE, CAP_VOFA_HIGH_RATE, CAP_LONG_RECORD, CAP_LOG_FLOOD):
            self.assertFalse(caps[name], name)
        self.assertEqual(
            UART_LOW_SPEED_DISABLED_CAPABILITIES,
            frozenset({CAP_IMAGE, CAP_VOFA_HIGH_RATE, CAP_LONG_RECORD, CAP_LOG_FLOOD}),
        )
        self.assertEqual(
            UART_BASELINE_CAPABILITIES,
            frozenset({CAP_WATCH, CAP_READ_VALUE, CAP_SHORT_RECORD, CAP_WRITE_ACK}),
        )
        # One baud below the advisory threshold still counts as low speed.
        self.assertFalse(uart_transport_caps(VOFA_HIGH_RATE_MIN_BAUD - 1)[CAP_VOFA_HIGH_RATE])
        self.assertEqual(VOFA_HIGH_RATE_MIN_BAUD, 921600)

    def test_high_rate_defaults_and_opt_in(self):
        caps = uart_transport_caps(921600)
        self.assertTrue(caps[CAP_VOFA_HIGH_RATE])
        for name in (CAP_IMAGE, CAP_LONG_RECORD, CAP_LOG_FLOOD):
            self.assertFalse(caps[name], name)
        for name in (CAP_WATCH, CAP_READ_VALUE, CAP_SHORT_RECORD, CAP_WRITE_ACK):
            self.assertTrue(caps[name], name)

        opted = uart_transport_caps(921600, opt_in=("long_record", "log_flood"))
        self.assertTrue(opted[CAP_LONG_RECORD])
        self.assertTrue(opted[CAP_LOG_FLOOD])
        self.assertFalse(opted[CAP_IMAGE])
        self.assertTrue(opted[CAP_VOFA_HIGH_RATE])

        # Explicit heavy-feature opt-in is possible at low baud too (caller's
        # risk); VOFA high rate still requires reaching the threshold.
        low = uart_transport_caps(115200, opt_in=("long_record", "vofa_high_rate"))
        self.assertTrue(low[CAP_LONG_RECORD])
        self.assertFalse(low[CAP_VOFA_HIGH_RATE])
        self.assertFalse(low[CAP_LOG_FLOOD])
        self.assertFalse(low[CAP_IMAGE])

    def test_capability_validation_and_image_refusal(self):
        for bad_baud in (0, -1, True, 1.5, "115200"):
            with self.subTest(baud=bad_baud):
                with self.assertRaises(ValueError):
                    uart_transport_caps(bad_baud)  # type: ignore[arg-type]
        # Image is explicitly not offered for the UART fallback in this round,
        # at any baud; opt-in must fail loudly instead of advertising it.
        for baud in (115200, 3_000_000):
            with self.subTest(baud=baud):
                with self.assertRaises(ValueError):
                    uart_transport_caps(baud, opt_in=(CAP_IMAGE,))
        with self.assertRaises(ValueError):
            uart_transport_caps(115200, opt_in=("not_a_feature",))
        with self.assertRaises(TypeError):
            uart_transport_caps(115200, opt_in="long_record")  # type: ignore[arg-type]

    def test_theoretical_8n1_byte_rate(self):
        for baud, expected in (
            (9600, 960),
            (115200, 11520),
            (921600, 92160),
            (1_000_000, 100000),
            (4_000_000, 400000),
        ):
            with self.subTest(baud=baud):
                self.assertEqual(uart_theoretical_bytes_per_second(baud), expected)
        for bad_baud in (0, -1, True, 115200.0):
            with self.subTest(baud=bad_baud):
                with self.assertRaises(ValueError):
                    uart_theoretical_bytes_per_second(bad_baud)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# Transport lifecycle, state, injection
# ---------------------------------------------------------------------------


class TransportBasicsTests(unittest.TestCase):
    def test_open_close_state_and_reopen(self):
        transport, pipe, _ = make_transport()
        self.assertEqual(transport.transport, "uart")
        self.assertEqual(UartTransport.transport, "uart")

        initial = transport.state()
        self.assertEqual(initial["transport"], "uart")
        self.assertEqual(initial["port"], "mem-uart")
        self.assertEqual(initial["baud"], 230400)
        self.assertFalse(initial["open"])
        self.assertFalse(initial["online"])
        self.assertFalse(initial["reader_alive"])
        self.assertIsNone(initial["backend"])
        self.assertEqual(initial["max_payload"], 512)
        self.assertEqual(initial["frames_rx"], 0)
        self.assertEqual(initial["frames_tx"], 0)
        self.assertEqual(initial["rx_queue_depth"], 0)
        self.assertEqual(initial["next_sequence"], 0)
        self.assertEqual(initial["open_count"], 0)
        self.assertEqual(initial["close_count"], 0)
        self.assertEqual(set(initial["errors"]), ERROR_KEYS)
        self.assertIsNone(initial["errors"]["last_error"])
        for key in ERROR_KEYS - {"last_error"}:
            self.assertEqual(initial["errors"][key], 0, key)

        with self.assertRaises(UartClosedError):
            transport.read(timeout=0.01)
        with self.assertRaises(UartClosedError):
            transport.write(b"not-open")

        self.assertIs(transport.open(), transport)
        self.assertIs(transport.open(), transport)  # idempotent
        opened = transport.state()
        self.assertTrue(opened["open"])
        self.assertTrue(opened["online"])
        self.assertTrue(opened["reader_alive"])
        self.assertEqual(opened["backend"], "injected")
        self.assertEqual(opened["open_count"], 1)

        # Consume auto sequence 0 in the first session so the reopen below can
        # verify that the link sequence counter survives open/close.
        self.assertEqual(transport.write(b"before-close").sequence, 0)
        pipe.received()

        # Queue a frame, then close without reading it; a fresh open clears it.
        encoder = UartFrameEncoder()
        stale = UartFrame(1, b"stale", 0)
        pipe.inject(encoder.encode(stale))
        self.assertTrue(
            wait_until(
                lambda: transport.state()["rx_queue_depth"] == 1
                and transport.state()["frames_rx"] == 1
            )
        )

        transport.close()
        closed = transport.state()
        self.assertFalse(closed["open"])
        self.assertFalse(closed["online"])
        self.assertFalse(closed["reader_alive"])
        self.assertEqual(closed["close_count"], 1)
        self.assertEqual(pipe.transport_side.close_calls, 1)
        with self.assertRaises(UartClosedError):
            transport.write(b"after-close")
        transport.close()  # idempotent, does not increment close_count again
        self.assertEqual(transport.state()["close_count"], 1)
        self.assertEqual(pipe.transport_side.close_calls, 1)

        # Reopen: stale decoded frame was cleared, new traffic works.
        transport.open()
        reopened = transport.state()
        self.assertTrue(reopened["open"])
        self.assertTrue(reopened["online"])
        self.assertEqual(reopened["open_count"], 2)
        self.assertEqual(reopened["rx_queue_depth"], 0)
        self.assertIsNone(transport.read(timeout=0.05))

        sent = transport.write(b"fresh")
        self.assertEqual(sent.sequence, 1)  # sequence counter survives sessions
        received = pipe.received()
        self.assertEqual(UartFrameDecoder().feed(received), [sent])

        reply = UartFrame(77, b"pong", 5)
        pipe.inject(encoder.encode(reply))
        self.assertEqual(transport.read(timeout=1.0), reply)

        transport.close()
        self.assertEqual(transport.state()["close_count"], 2)
        self.assertEqual(pipe.transport_side.open_calls, 1)

    def test_factory_arguments_and_no_rt1064_or_cdc_wakeup(self):
        transport, pipe, captured = make_transport(
            port="uart-custom-7",
            baud=250000,
            poll_timeout=0.03,
            write_timeout=0.07,
            send_timeout=0.5,
        )
        transport.open()
        self.assertEqual(
            captured,
            {
                "port": "uart-custom-7",
                "baudrate": 250000,
                "timeout": 0.03,
                "write_timeout": 0.07,  # min(write_timeout, send_timeout)
            },
        )
        state = transport.state()
        self.assertEqual(state["port"], "uart-custom-7")
        self.assertEqual(state["baud"], 250000)
        self.assertEqual(state["backend"], "injected")

        frame = transport.write(b"ping")
        pipe.received()
        reply = UartFrame(3, b"pong", 0)
        pipe.inject(UartFrameEncoder().encode(reply))
        self.assertEqual(transport.read(timeout=1.0), reply)
        transport.close()

        # No DTR/RTS toggling and no reset_input_buffer (what wake_cdc_port does).
        self.assertEqual(pipe.transport_side.dtr_writes, 0)
        self.assertEqual(pipe.transport_side.rts_writes, 0)
        self.assertIsNone(pipe.transport_side.dtr)
        self.assertIsNone(pipe.transport_side.rts)
        self.assertEqual(pipe.transport_side.reset_input_buffer_calls, 0)
        self.assertFalse(hasattr(uart, "wake_cdc_port"))
        # Arbitrary port names and baud rates are accepted; no RT1064 list is
        # baked into the transport.
        self.assertEqual(frame.sequence, 0)

    def test_injected_serial_instance_is_used_and_closed(self):
        pipe = MemoryPipe(timeout=0.02, write_timeout=0.05)
        transport = UartTransport("injected-uart", 460800, serial_instance=pipe.transport_side)
        self.assertIsNone(transport.state()["backend"])
        transport.open()
        state = transport.state()
        self.assertTrue(state["open"])
        self.assertEqual(state["backend"], "injected")
        self.assertEqual(state["baud"], 460800)

        sent = transport.write(b"hello")
        self.assertEqual(UartFrameDecoder().feed(pipe.received()), [sent])
        reply = UartFrame(9, b"reply", 1)
        pipe.inject(UartFrameEncoder().encode(reply))
        self.assertEqual(transport.read(timeout=1.0), reply)

        transport.close()
        self.assertGreaterEqual(pipe.transport_side.close_calls, 1)
        self.assertFalse(pipe.transport_side.is_open)

        # A closed injected instance is reopened through its own open() method.
        transport.open()
        self.assertTrue(pipe.transport_side.is_open)
        self.assertEqual(pipe.transport_side.open_calls, 1)
        self.assertEqual(transport.state()["open_count"], 2)
        again = transport.write(b"again")
        self.assertEqual(again.sequence, 1)
        pipe.received()
        transport.close()

    def test_constructor_argument_validation(self):
        for bad_port in ("", None, 123):
            with self.subTest(port=bad_port):
                with self.assertRaises(ValueError):
                    UartTransport(bad_port, 115200)  # type: ignore[arg-type]
        for bad_baud in (0, -1, True, 1.5, "115200"):
            with self.subTest(baud=bad_baud):
                with self.assertRaises(ValueError):
                    UartTransport("p", bad_baud)  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            UartTransport("p", serial_factory=lambda **kw: None, serial_instance=object())
        with self.assertRaises(TypeError):
            UartTransport("p", serial_factory="not-callable")  # type: ignore[arg-type]
        for bad_payload_limit in (-1, 65536, True, 1.5):
            with self.subTest(max_payload=bad_payload_limit):
                with self.assertRaises((TypeError, ValueError)):
                    UartTransport("p", max_payload=bad_payload_limit)  # type: ignore[arg-type]
        for name in ("rx_queue_size", "tx_queue_size"):
            for bad in (0, -1, True, 1.5):
                with self.subTest(name=name, value=bad):
                    with self.assertRaises((TypeError, ValueError)):
                        UartTransport("p", **{name: bad})
        for name in ("poll_timeout", "write_timeout", "send_timeout"):
            for bad in (0, -0.1, float("nan"), float("inf"), True, "0.1"):
                with self.subTest(name=name, value=bad):
                    with self.assertRaises((TypeError, ValueError)):
                        UartTransport("p", **{name: bad})
        with self.assertRaises(ValueError):
            UartTransport("p", initial_sequence=0x10000)
        with self.assertRaises(ValueError):
            UartTransport("p", initial_sequence=-1)

    def test_open_failure_is_reported(self):
        calls = {"count": 0}

        def bad_factory(**kwargs):
            calls["count"] += 1
            raise OSError("port missing")

        transport = UartTransport("missing-uart", 115200, serial_factory=bad_factory)
        with self.assertRaises(UartOpenError) as ctx:
            transport.open()
        self.assertIsInstance(ctx.exception.__cause__, OSError)
        state = transport.state()
        self.assertFalse(state["open"])
        self.assertFalse(state["online"])
        self.assertEqual(state["open_count"], 0)
        self.assertEqual(state["errors"]["open_errors"], 1)
        self.assertIn("port missing", state["errors"]["last_error"])
        self.assertIsNone(state["backend"])
        self.assertEqual(pipe_calls := calls["count"], 1)

        with self.assertRaises(UartOpenError):
            transport.open()
        self.assertEqual(calls["count"], 2)
        self.assertEqual(transport.state()["errors"]["open_errors"], 2)
        self.assertEqual(pipe_calls, 1)

        # A factory that returns None is also an open failure, not a silent
        # half-open transport.
        none_transport = UartTransport("none-uart", serial_factory=lambda **kw: None)
        with self.assertRaises(UartOpenError):
            none_transport.open()
        state = none_transport.state()
        self.assertFalse(state["open"])
        self.assertEqual(state["errors"]["open_errors"], 1)
        self.assertIn("returned None", state["errors"]["last_error"])

    def test_read_write_roundtrip_and_timeouts(self):
        transport, pipe, _ = make_transport(baud=115200)
        transport.open()
        sent = transport.write(b"\x00hello\xC0", frame_type=5)
        self.assertIsInstance(sent, UartFrame)
        self.assertEqual(sent.sequence, 0)
        self.assertEqual(sent.payload, b"\x00hello\xC0")
        self.assertEqual(sent.frame_type, 5)

        wire = pipe.received()
        self.assertEqual(UartFrameEncoder().encode(sent), wire)

        reply = UartFrame(42, b"world", 9)
        reply_wire = UartFrameEncoder().encode(reply)
        pipe.inject(reply_wire)
        self.assertEqual(transport.read(timeout=1.0), reply)

        start = time.monotonic()
        self.assertIsNone(transport.read(timeout=0.05))
        elapsed = time.monotonic() - start
        self.assertGreaterEqual(elapsed, 0.03)
        self.assertLess(elapsed, 1.0)
        start = time.monotonic()
        self.assertIsNone(transport.read(timeout=0))
        self.assertLess(time.monotonic() - start, 0.2)

        for bad_timeout in (-0.1, float("nan"), float("inf"), True, "0.1"):
            with self.subTest(timeout=bad_timeout):
                with self.assertRaises((TypeError, ValueError)):
                    transport.read(timeout=bad_timeout)  # type: ignore[arg-type]

        state = transport.state()
        self.assertEqual(state["frames_tx"], 1)
        self.assertEqual(state["frames_rx"], 1)
        self.assertEqual(state["bytes_tx"], len(wire))
        self.assertEqual(state["bytes_rx"], len(reply_wire))
        self.assertEqual(state["next_sequence"], 1)
        self.assertEqual(state["rx_queue_depth"], 0)
        for key in ERROR_KEYS - {"last_error"}:
            self.assertEqual(state["errors"][key], 0, key)
        self.assertIsNone(state["errors"]["last_error"])
        transport.close()

    def test_state_returns_independent_snapshots(self):
        transport, pipe, _ = make_transport()
        transport.open()
        first = transport.state()
        first["errors"]["bad_crc"] = 999
        first["errors"]["last_error"] = "tampered"
        first["frames_tx"] = 100
        first["baud"] = 1
        first["port"] = "tampered"
        second = transport.state()
        self.assertEqual(second["errors"]["bad_crc"], 0)
        self.assertIsNone(second["errors"]["last_error"])
        self.assertEqual(second["frames_tx"], 0)
        self.assertEqual(second["baud"], 230400)
        self.assertEqual(second["port"], "mem-uart")
        transport.close()

    def test_write_and_read_argument_validation_without_side_effects(self):
        transport, pipe, _ = make_transport(max_payload=4)
        transport.open()
        bad_calls = [
            (dict(payload="text"), TypeError),
            (dict(payload=b"12345"), UartFrameTooLarge),
            (dict(payload=b"ok", sequence=0x10000), ValueError),
            (dict(payload=b"ok", sequence=-1), ValueError),
            (dict(payload=b"ok", sequence=True), TypeError),
            (dict(payload=b"ok", frame_type=256), ValueError),
            (dict(payload=b"ok", frame_type=-1), ValueError),
            (dict(payload=b"ok", timeout=0), ValueError),
            (dict(payload=b"ok", timeout=-0.1), ValueError),
            (dict(payload=b"ok", timeout=float("nan")), ValueError),
            (dict(payload=b"ok", timeout=float("inf")), ValueError),
            (dict(payload=b"ok", timeout="0.1"), TypeError),
        ]
        for kwargs, expected in bad_calls:
            with self.subTest(kwargs=kwargs):
                payload = kwargs.pop("payload")
                with self.assertRaises(expected):
                    transport.write(payload, **kwargs)  # type: ignore[arg-type]
        state = transport.state()
        self.assertEqual(pipe.received(), b"")
        self.assertEqual(state["frames_tx"], 0)
        self.assertEqual(state["bytes_tx"], 0)
        self.assertEqual(state["next_sequence"], 0)
        self.assertFalse(state["tx_busy"])
        self.assertEqual(state["tx_inflight"], 0)

        # A rejected oversize write is a UartFrameError (ValueError), too.
        with self.assertRaises(UartFrameError):
            transport.write(b"12345")

        good = transport.write(b"1234")
        self.assertEqual(good.sequence, 0)
        self.assertEqual(UartFrameDecoder().feed(pipe.received()), [good])
        self.assertEqual(transport.state()["next_sequence"], 1)
        transport.close()


# ---------------------------------------------------------------------------
# Transport framing, backpressure, concurrency
# ---------------------------------------------------------------------------


class TransportTrafficTests(unittest.TestCase):
    def test_transport_fragmented_and_coalesced_stream(self):
        transport, pipe, _ = make_transport()
        transport.open()
        encoder = UartFrameEncoder()
        frames = [
            UartFrame(1, bytes([0x00, 0xC0, 0xDB, 0xDC, 0xDD]), 1),
            UartFrame(2, b"", 0),
            UartFrame(3, b"abc", 2),
        ]
        wires = [encoder.encode(frame) for frame in frames]

        # Byte-by-byte arrival through the real reader thread.
        for byte in wires[0]:
            pipe.inject(bytes([byte]))
        self.assertEqual(transport.read(timeout=1.0), frames[0])

        # Coalesced frames with extra empty delimiters in one read chunk.
        second_stream = b"\xC0" + wires[1] + b"\xC0\xC0" + wires[2] + b"\xC0"
        pipe.inject(second_stream)
        self.assertEqual(transport.read(timeout=1.0), frames[1])
        self.assertEqual(transport.read(timeout=1.0), frames[2])
        self.assertIsNone(transport.read(timeout=0.05))

        self.assertTrue(
            wait_until(
                lambda: transport.state()["frames_rx"] == 3
                and transport.state()["bytes_rx"] == len(wires[0]) + len(second_stream)
                and transport.state()["rx_queue_depth"] == 0
            )
        )
        state = transport.state()
        self.assertEqual(state["frames_rx"], 3)
        self.assertEqual(state["bytes_rx"], len(wires[0]) + len(second_stream))
        self.assertEqual(state["rx_queue_depth"], 0)
        for key in ERROR_KEYS - {"last_error"}:
            self.assertEqual(state["errors"][key], 0, key)
        transport.close()

    def test_transport_bad_crc_and_oversize_are_counted(self):
        transport, pipe, _ = make_transport()
        transport.open()
        encoder = UartFrameEncoder()

        bad_wire = bytearray(encoder.encode(UartFrame(1, b"payload", 0)))
        bad_wire[FRAME_HEADER_SIZE] ^= 0x01  # payload[0] 'p' -> 'q'; not a SLIP byte
        good_after_bad = UartFrame(2, b"survives", 1)
        pipe.inject(bytes(bad_wire) + encoder.encode(good_after_bad))
        self.assertEqual(transport.read(timeout=1.0), good_after_bad)

        # A 600-byte payload built with a larger encoder exceeds this
        # transport's default max_payload (512): dropped as too_large.
        huge = UartFrameEncoder(max_payload=1000).encode(UartFrame(3, b"x" * 600, 0))
        good_after_huge = UartFrame(4, b"after", 0)
        pipe.inject(huge + encoder.encode(good_after_huge))
        self.assertEqual(transport.read(timeout=1.0), good_after_huge)

        self.assertTrue(
            wait_until(
                lambda: transport.state()["errors"]["bad_crc"] == 1
                and transport.state()["errors"]["too_large"] == 1
            )
        )
        state = transport.state()
        errors = state["errors"]
        self.assertEqual(errors["bad_crc"], 1)
        self.assertEqual(errors["too_large"], 1)
        self.assertEqual(errors["bad_length"], 0)
        self.assertEqual(errors["bad_header"], 0)
        self.assertEqual(errors["bad_escape"], 0)
        self.assertEqual(errors["rx_dropped"], 0)
        self.assertEqual(state["frames_rx"], 2)
        self.assertEqual(state["rx_queue_depth"], 0)
        transport.close()

    def test_transport_rx_backpressure_drops_oldest(self):
        transport, pipe, _ = make_transport(rx_queue_size=2)
        transport.open()
        encoder = UartFrameEncoder()
        frames = [UartFrame(i, f"frame-{i}".encode(), 0) for i in range(5)]
        pipe.inject(b"".join(encoder.encode(frame) for frame in frames))

        self.assertTrue(
            wait_until(
                lambda: (
                    (state := transport.state())["frames_rx"] == 5
                    and state["rx_queue_depth"] == 2
                    and state["errors"]["rx_dropped"] == 3
                ),
                timeout=2.0,
            )
        )
        state = transport.state()
        self.assertEqual(state["rx_queue_capacity"], 2)
        self.assertEqual(state["frames_rx"], 5)
        self.assertEqual(state["errors"]["rx_dropped"], 3)

        # Capacity is bounded and the newest frames are kept (drop-oldest).
        self.assertEqual(transport.read(timeout=1.0), frames[3])
        self.assertEqual(transport.read(timeout=1.0), frames[4])
        self.assertIsNone(transport.read(timeout=0.05))
        state = transport.state()
        self.assertEqual(state["rx_queue_depth"], 0)
        self.assertEqual(state["errors"]["rx_dropped"], 3)
        self.assertEqual(state["errors"]["bad_crc"], 0)
        transport.close()

    def test_transport_sequence_wrap_and_explicit_sequence(self):
        transport, pipe, _ = make_transport(initial_sequence=0xFFFE)
        transport.open()
        returned = [transport.write(b"a") for _ in range(3)]
        self.assertEqual([frame.sequence for frame in returned], [0xFFFE, 0xFFFF, 0])
        self.assertEqual(transport.state()["next_sequence"], 1)
        self.assertEqual(transport.state()["frames_tx"], 3)

        explicit = transport.write(b"explicit", sequence=0x1234, frame_type=7)
        self.assertEqual(explicit.sequence, 0x1234)
        self.assertEqual(explicit.frame_type, 7)
        # An explicit sequence does not move the auto counter.
        self.assertEqual(transport.state()["next_sequence"], 1)

        last = transport.write(b"after")
        self.assertEqual(last.sequence, 1)
        state = transport.state()
        self.assertEqual(state["next_sequence"], 2)
        self.assertEqual(state["frames_tx"], 5)

        received = pipe.received()
        self.assertEqual(state["bytes_tx"], len(received))
        decoded = UartFrameDecoder().feed(received)
        self.assertEqual(
            decoded,
            [
                UartFrame(0xFFFE, b"a", 0),
                UartFrame(0xFFFF, b"a", 0),
                UartFrame(0, b"a", 0),
                UartFrame(0x1234, b"explicit", 7),
                UartFrame(1, b"after", 0),
            ],
        )
        transport.close()

    def test_transport_max_payload_configurable_and_enforced(self):
        transport, pipe, _ = make_transport(max_payload=8)
        transport.open()
        self.assertEqual(transport.state()["max_payload"], 8)

        ok = transport.write(b"\xC0" * 8)
        self.assertEqual(UartFrameDecoder(max_payload=8).feed(pipe.received()), [ok])

        with self.assertRaises(UartFrameTooLarge) as ctx:
            transport.write(b"x" * 9)
        self.assertIsInstance(ctx.exception, UartFrameError)
        self.assertIsInstance(ctx.exception, ValueError)
        self.assertEqual(ctx.exception.reason, "too_large")
        self.assertEqual(pipe.received(), b"")
        state = transport.state()
        self.assertEqual(state["frames_tx"], 1)
        self.assertEqual(state["next_sequence"], 1)
        self.assertEqual(state["errors"]["send_timeouts"], 0)
        self.assertEqual(state["errors"]["write_errors"], 0)

        # RX side uses the same limit: a 9-byte payload is dropped as
        # too_large, while a following in-limit frame is still delivered.
        big = UartFrameEncoder(max_payload=9).encode(UartFrame(5, b"x" * 9, 0))
        good = UartFrame(6, b"y" * 8, 1)
        pipe.inject(big + UartFrameEncoder(max_payload=8).encode(good))
        self.assertEqual(transport.read(timeout=1.0), good)
        self.assertTrue(wait_until(lambda: transport.state()["errors"]["too_large"] == 1))
        self.assertEqual(transport.state()["max_payload"], 8)
        transport.close()

    def test_transport_partial_writes_complete(self):
        transport, pipe, _ = make_transport()
        pipe.transport_side.max_write_chunk = 3
        transport.open()
        payload = bytes([0xC0, 0xDB, 0x00, 1, 2, 3, 0xDD, 0xDC]) + b"partial-write-test" * 2
        frame = transport.write(payload)
        wire = pipe.received()
        self.assertGreater(pipe.transport_side.write_entries, 1)
        self.assertEqual(UartFrameDecoder().feed(wire), [frame])
        state = transport.state()
        self.assertEqual(state["frames_tx"], 1)
        self.assertEqual(state["bytes_tx"], len(wire))
        self.assertEqual(state["errors"]["write_errors"], 0)
        self.assertEqual(state["errors"]["send_timeouts"], 0)
        self.assertFalse(state["tx_busy"])
        self.assertEqual(state["tx_inflight"], 0)
        transport.close()

    def test_transport_concurrent_writers_are_serialized(self):
        transport, pipe, _ = make_transport(tx_queue_size=8, send_timeout=3.0)
        pipe.transport_side.max_write_chunk = 2
        transport.open()
        worker_count, per_worker = 4, 10
        expected_payloads = [
            bytes([0xC0, 0xDB, 0x00, worker, index]) + f"worker-{worker}-{index}".encode()
            for worker in range(worker_count)
            for index in range(per_worker)
        ]
        results = []
        errors = []
        results_lock = threading.Lock()
        barrier = threading.Barrier(worker_count)

        def worker(worker_id):
            try:
                barrier.wait(timeout=2.0)
                for index in range(per_worker):
                    payload = bytes([0xC0, 0xDB, 0x00, worker_id, index]) + (
                        f"worker-{worker_id}-{index}".encode()
                    )
                    frame = transport.write(payload)
                    with results_lock:
                        results.append(frame.sequence)
            except BaseException as exc:  # pragma: no cover - diagnostic path
                with results_lock:
                    errors.append(exc)

        threads = [
            threading.Thread(target=worker, args=(worker_id,), daemon=True)
            for worker_id in range(worker_count)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(6.0)
            self.assertFalse(thread.is_alive(), "writer thread did not finish")

        self.assertEqual(errors, [])
        self.assertEqual(sorted(results), list(range(worker_count * per_worker)))
        received = pipe.received()
        decoded = UartFrameDecoder().feed(received)
        self.assertEqual(len(decoded), worker_count * per_worker)
        # Sequence numbers are allocated while holding the TX lock, so wire
        # order and auto sequence order agree even with 4 concurrent writers.
        self.assertEqual([frame.sequence for frame in decoded], list(range(40)))
        self.assertEqual({frame.payload for frame in decoded}, set(expected_payloads))
        self.assertEqual(len({frame.payload for frame in decoded}), len(expected_payloads))
        state = transport.state()
        self.assertEqual(state["frames_tx"], 40)
        self.assertEqual(state["bytes_tx"], len(received))
        self.assertEqual(state["next_sequence"], 40)
        self.assertEqual(state["errors"]["send_timeouts"], 0)
        self.assertEqual(state["errors"]["backpressure_timeouts"], 0)
        self.assertEqual(state["errors"]["write_errors"], 0)
        self.assertFalse(state["tx_busy"])
        self.assertEqual(state["tx_inflight"], 0)
        transport.close()

    def test_transport_backpressure_times_out_excess_writer(self):
        transport, pipe, _ = make_transport(
            tx_queue_size=1, send_timeout=1.0, write_timeout=0.05
        )
        gate = threading.Event()
        pipe.transport_side.write_gate = gate
        transport.open()

        payload_a = b"first-blocked"
        payload_b = b"second-should-timeout"
        outcome = {}
        writer_errors = []

        def writer_a():
            try:
                outcome["frame"] = transport.write(payload_a, timeout=2.0)
            except BaseException as exc:  # pragma: no cover - diagnostic path
                writer_errors.append(exc)

        thread = threading.Thread(target=writer_a, daemon=True)
        thread.start()
        self.assertTrue(pipe.transport_side.write_started.wait(1.0))
        self.assertTrue(
            wait_until(
                lambda: transport.state()["tx_busy"]
                and transport.state()["tx_inflight"] == 1
            )
        )

        start = time.monotonic()
        with self.assertRaises(UartSendTimeout) as ctx:
            transport.write(payload_b, timeout=0.08)
        elapsed = time.monotonic() - start
        self.assertGreaterEqual(elapsed, 0.05)
        self.assertLess(elapsed, 1.0)
        self.assertEqual(ctx.exception.sent, 0)
        self.assertEqual(ctx.exception.total, 0)

        blocked = transport.state()
        self.assertEqual(blocked["errors"]["send_timeouts"], 1)
        self.assertEqual(blocked["errors"]["backpressure_timeouts"], 1)
        self.assertEqual(blocked["errors"]["write_errors"], 0)
        self.assertEqual(blocked["frames_tx"], 0)
        self.assertEqual(blocked["bytes_tx"], 0)
        self.assertEqual(blocked["tx_inflight"], 1)
        self.assertTrue(blocked["tx_busy"])
        self.assertIsNotNone(blocked["errors"]["last_error"])
        self.assertIn("TX", blocked["errors"]["last_error"])

        # Release the gate: the admitted writer completes, and the timed-out
        # second writer never reached the backend.
        gate.set()
        thread.join(3.0)
        self.assertFalse(thread.is_alive())
        self.assertEqual(writer_errors, [])
        frame_a = outcome["frame"]
        self.assertEqual(frame_a.sequence, 0)
        self.assertEqual(frame_a.payload, payload_a)
        received = pipe.received()
        self.assertEqual([frame.payload for frame in UartFrameDecoder().feed(received)], [payload_a])

        after = transport.state()
        self.assertEqual(after["frames_tx"], 1)
        self.assertEqual(after["bytes_tx"], len(received))
        self.assertEqual(after["errors"]["send_timeouts"], 1)
        self.assertEqual(after["errors"]["backpressure_timeouts"], 1)
        self.assertEqual(after["tx_inflight"], 0)
        self.assertFalse(after["tx_busy"])
        self.assertEqual(after["next_sequence"], 1)

        # Capacity is available again; the next writer succeeds.
        frame_c = transport.write(payload_b, timeout=1.0)
        self.assertEqual(frame_c.sequence, 1)
        self.assertEqual(
            [frame.payload for frame in UartFrameDecoder().feed(pipe.received())], [payload_b]
        )
        self.assertEqual(transport.state()["frames_tx"], 2)
        transport.close()

    def test_transport_send_timeout_when_backend_stalls(self):
        transport, pipe, _ = make_transport(send_timeout=0.08, write_timeout=0.05)
        gate = threading.Event()
        pipe.transport_side.write_gate = gate
        transport.open()
        payload = b"never-completes"
        expected_wire = UartFrameEncoder().encode(UartFrame(0, payload, 0))

        start = time.monotonic()
        with self.assertRaises(UartSendTimeout) as ctx:
            transport.write(payload)
        elapsed = time.monotonic() - start
        self.assertGreaterEqual(elapsed, 0.05)
        self.assertLess(elapsed, 1.0)
        self.assertEqual(ctx.exception.sent, 0)
        self.assertEqual(ctx.exception.total, len(expected_wire))

        state = transport.state()
        self.assertEqual(state["errors"]["send_timeouts"], 1)
        self.assertEqual(state["errors"]["backpressure_timeouts"], 0)
        self.assertEqual(state["errors"]["write_errors"], 0)
        self.assertEqual(state["frames_tx"], 0)
        self.assertEqual(state["bytes_tx"], 0)
        self.assertEqual(state["tx_inflight"], 0)
        self.assertFalse(state["tx_busy"])
        self.assertIn("send timeout", state["errors"]["last_error"])
        self.assertEqual(pipe.received(), b"")
        gate.set()
        transport.close()

    def test_transport_send_timeout_reports_partial_progress(self):
        transport, pipe, _ = make_transport(send_timeout=0.08, write_timeout=0.05)
        pipe.transport_side.max_write_chunk = 3
        pipe.transport_side.stall_after_bytes = 3
        transport.open()
        payload = b"partial-progress-timeout"
        expected_wire = UartFrameEncoder().encode(UartFrame(0, payload, 0))

        start = time.monotonic()
        with self.assertRaises(UartSendTimeout) as ctx:
            transport.write(payload)
        elapsed = time.monotonic() - start
        self.assertGreaterEqual(elapsed, 0.05)
        self.assertLess(elapsed, 1.0)
        self.assertEqual(ctx.exception.sent, 3)
        self.assertEqual(ctx.exception.total, len(expected_wire))
        self.assertLess(ctx.exception.sent, ctx.exception.total)

        state = transport.state()
        self.assertEqual(state["errors"]["send_timeouts"], 1)
        self.assertEqual(state["errors"]["backpressure_timeouts"], 0)
        self.assertEqual(state["errors"]["write_errors"], 0)
        self.assertEqual(state["frames_tx"], 0)
        self.assertEqual(state["bytes_tx"], 0)
        self.assertFalse(state["tx_busy"])
        self.assertEqual(state["tx_inflight"], 0)
        self.assertEqual(pipe.received(), expected_wire[:3])
        transport.close()

    def test_transport_write_error_maps_and_recovers(self):
        transport, pipe, _ = make_transport()
        transport.open()
        pipe.transport_side.write_failure = OSError("simulated broken pipe")
        with self.assertRaises(UartWriteError) as ctx:
            transport.write(b"boom")
        self.assertIsInstance(ctx.exception.__cause__, OSError)
        self.assertIn("simulated broken pipe", str(ctx.exception))
        state = transport.state()
        self.assertTrue(state["open"])
        self.assertEqual(state["errors"]["write_errors"], 1)
        self.assertEqual(state["errors"]["send_timeouts"], 0)
        self.assertEqual(state["frames_tx"], 0)
        self.assertEqual(state["bytes_tx"], 0)
        self.assertEqual(state["tx_inflight"], 0)
        self.assertFalse(state["tx_busy"])
        self.assertIn("broken pipe", state["errors"]["last_error"])
        # The sequence was allocated just before the failed backend write and
        # is not reused; the next successful write gets the following number.
        self.assertEqual(state["next_sequence"], 1)

        pipe.transport_side.write_failure = None
        frame = transport.write(b"ok")
        self.assertEqual(frame.sequence, 1)
        self.assertEqual(UartFrameDecoder().feed(pipe.received()), [frame])
        state = transport.state()
        self.assertEqual(state["frames_tx"], 1)
        self.assertEqual(state["errors"]["write_errors"], 1)  # cumulative
        self.assertEqual(state["next_sequence"], 2)
        transport.close()


# ---------------------------------------------------------------------------
# Transport close/error lifecycle
# ---------------------------------------------------------------------------


class TransportLifecycleTests(unittest.TestCase):
    def test_close_unblocks_blocking_read(self):
        transport, pipe, _ = make_transport()
        transport.open()
        outcome = {}

        def reader():
            try:
                outcome["frame"] = transport.read(timeout=None)
            except BaseException as exc:
                outcome["error"] = exc

        start = time.monotonic()
        thread = threading.Thread(target=reader, daemon=True)
        thread.start()
        time.sleep(0.05)  # give the reader time to block in read(None)
        self.assertTrue(thread.is_alive())
        transport.close()
        thread.join(2.0)
        self.assertFalse(thread.is_alive())
        self.assertIsInstance(outcome.get("error"), UartClosedError)
        self.assertLess(time.monotonic() - start, 1.5)
        self.assertNotIn("frame", outcome)

    def test_close_drains_queued_frames_then_raises_closed(self):
        transport, pipe, _ = make_transport()
        transport.open()
        encoder = UartFrameEncoder()
        frames = [UartFrame(10, b"one", 0), UartFrame(11, b"two", 1)]
        pipe.inject(b"".join(encoder.encode(frame) for frame in frames))
        self.assertTrue(
            wait_until(
                lambda: transport.state()["frames_rx"] == 2
                and transport.state()["rx_queue_depth"] == 2
            )
        )
        transport.close()
        # Frames decoded before close remain readable; once empty, read raises.
        self.assertEqual(transport.read(timeout=0), frames[0])
        self.assertEqual(transport.read(timeout=0), frames[1])
        with self.assertRaises(UartClosedError):
            transport.read(timeout=0)
        with self.assertRaises(UartClosedError):
            transport.read(timeout=0.01)
        with self.assertRaises(UartClosedError):
            transport.write(b"nope")
        state = transport.state()
        self.assertFalse(state["open"])
        self.assertFalse(state["online"])
        self.assertEqual(state["frames_rx"], 2)
        self.assertEqual(state["frames_tx"], 0)
        self.assertEqual(state["rx_queue_depth"], 0)
        self.assertEqual(state["errors"]["rx_dropped"], 0)
        transport.close()  # idempotent

    def test_close_interrupts_blocked_write(self):
        transport, pipe, _ = make_transport(send_timeout=3.0, write_timeout=0.05)
        gate = threading.Event()
        pipe.transport_side.write_gate = gate
        transport.open()
        outcome = {}

        def writer():
            try:
                outcome["frame"] = transport.write(b"blocked", timeout=5.0)
            except BaseException as exc:
                outcome["error"] = exc

        thread = threading.Thread(target=writer, daemon=True)
        thread.start()
        self.assertTrue(pipe.transport_side.write_started.wait(1.0))
        self.assertTrue(wait_until(lambda: transport.state()["tx_busy"]))
        transport.close()
        thread.join(2.0)
        self.assertFalse(thread.is_alive(), "blocked writer was not interrupted by close")
        self.assertIsInstance(outcome.get("error"), UartClosedError)
        self.assertNotIn("frame", outcome)

        state = transport.state()
        self.assertFalse(state["open"])
        self.assertEqual(state["frames_tx"], 0)
        self.assertEqual(state["bytes_tx"], 0)
        self.assertEqual(state["errors"]["write_errors"], 0)
        self.assertEqual(state["errors"]["send_timeouts"], 0)
        self.assertEqual(state["errors"]["backpressure_timeouts"], 0)
        self.assertEqual(state["tx_inflight"], 0)
        self.assertFalse(state["tx_busy"])
        gate.set()

    def test_reader_failure_sets_state_and_read_raises(self):
        pipe = MemoryPipe(timeout=0.02, write_timeout=0.05)
        pipe.transport_side.read_failure = OSError("simulated cable unplugged")

        def factory(**kwargs):
            return pipe.transport_side

        transport = UartTransport("mem-uart", 230400, serial_factory=factory)
        transport.open()
        self.assertTrue(
            wait_until(
                lambda: transport.state()["errors"]["read_errors"] == 1
                and not transport.state()["reader_alive"],
                timeout=2.0,
            )
        )
        state = transport.state()
        self.assertTrue(state["open"])
        self.assertFalse(state["online"])
        self.assertFalse(state["reader_alive"])
        self.assertEqual(state["errors"]["read_errors"], 1)
        self.assertEqual(state["errors"]["write_errors"], 0)
        self.assertIn("simulated cable unplugged", state["errors"]["last_error"])

        start = time.monotonic()
        with self.assertRaises(UartReadError) as ctx:
            transport.read(timeout=1.0)
        self.assertLess(time.monotonic() - start, 0.5)
        self.assertIn("simulated cable unplugged", str(ctx.exception))
        self.assertIsInstance(ctx.exception.__cause__, OSError)

        transport.close()
        state = transport.state()
        self.assertFalse(state["open"])
        self.assertEqual(state["close_count"], 1)
        with self.assertRaises(UartClosedError):
            transport.read(timeout=0)

    def test_reopen_resets_partial_receive_state(self):
        transport, pipe, _ = make_transport()
        transport.open()
        encoder = UartFrameEncoder()
        first = UartFrame(20, b"first-frame", 0)
        wire = encoder.encode(first)
        # Feed all but the last 4 bytes, let the reader consume them, then
        # close and reopen: the partial decoder state must be discarded.
        prefix = wire[:-4]
        pipe.inject(prefix)
        self.assertTrue(wait_until(lambda: transport.state()["bytes_rx"] == len(prefix)))
        transport.close()
        transport.open()
        suffix = wire[-4:] + b"\xC0"  # would complete the old frame if not reset
        pipe.inject(suffix)
        self.assertIsNone(transport.read(timeout=0.08))
        state = transport.state()
        # The partial prefix was discarded by open(); the orphaned suffix is
        # not a valid frame and never yields the old frame.
        self.assertEqual(state["frames_rx"], 0)
        self.assertGreaterEqual(
            state["errors"]["bad_crc"]
            + state["errors"]["bad_length"]
            + state["errors"]["bad_header"]
            + state["errors"]["bad_escape"],
            1,
        )

        second = UartFrame(21, b"second-frame", 0)
        pipe.inject(encoder.encode(second))
        self.assertEqual(transport.read(timeout=1.0), second)
        self.assertEqual(transport.state()["frames_rx"], 1)
        transport.close()


if __name__ == "__main__":
    unittest.main()
