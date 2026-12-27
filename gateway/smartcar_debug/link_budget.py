"""Admission control for the MCU's shared, periodic Agent v2 sample stream."""

from __future__ import annotations

from dataclasses import dataclass
from math import ceil
from collections import deque
from threading import Lock
import time

from . import agent_protocol as wire
from .spi_transport import SPI_SLOT_PAYLOAD_MAX, SPI_SLOT_SIZE


@dataclass(frozen=True)
class LinkBudget:
    """Keep a quarter of the nominal link available for commands and jitter.

    UART is a byte stream. Each SPI response can carry several complete COBS
    frames, but one periodic group should fit even with one update per poll.
    """
    transport: str
    max_bytes_per_second: int
    baud: int | None = None
    speed_hz: int | None = None
    poll_us: int | None = None
    polls_per_second: float | None = None

    @classmethod
    def uart(cls, baud):
        # 8N1 includes a start and a stop bit for every eight data bits.
        return cls("uart", baud * 3 // 40, baud=baud)

    @classmethod
    def spi(cls, speed_hz, poll_us):
        # poll_us is the minimum CS-high time, in addition to the wire time.
        rate = 0.75 / (SPI_SLOT_SIZE * 8 / speed_hz + poll_us / 1_000_000)
        return cls("spi", int(rate * SPI_SLOT_PAYLOAD_MAX), speed_hz=speed_hz,
                   poll_us=poll_us, polls_per_second=rate)

    def describe(self, grouped, *, max_groups=4, check=False):
        byte_rate = frame_rate = peak = 0.0
        for period, fields in grouped.items():
            raw = wire.HEADER_SIZE + wire.GROUP_SAMPLE.size + sum(field.size for field in fields)
            if self.baud:
                raw += wire.UART_CRC_SIZE
            # COBS code byte, one extra code per full 254-byte run, delimiter.
            encoded = raw + raw // 254 + 2
            hz = 1000 / period
            frame_rate += hz
            peak = max(peak, hz)
            byte_rate += hz * encoded
        load = byte_rate / self.max_bytes_per_second
        if self.polls_per_second:
            load = max(load, peak / self.polls_per_second)
        if check and load > 1:
            if len(grouped) == 1:
                period = next(iter(grouped))
                hint = f"请将采样周期调至至少 {ceil(period * load)} ms"
            else:
                hint = f"请合并相近周期、减少变量，或将各周期至少放大 {ceil(load * 10) / 10:g} 倍"
            name = f"UART {self.baud} 8N1" if self.baud else f"SPI {self.speed_hz} Hz"
            detail = f"预计 {ceil(byte_rate)} B/s，可用 {self.max_bytes_per_second} B/s"
            if self.polls_per_second and peak > self.polls_per_second:
                detail += f"，最快组 {peak:g} Hz，轮询预算 {self.polls_per_second:.1f} Hz"
            raise ValueError(f"{name} 采样超出链路预算（{detail}）。{hint}，原方案保持不变")
        result = dict(transport=self.transport, max_bytes_per_second=self.max_bytes_per_second,
                      max_frames_per_second=None, sample_bytes_per_second=ceil(byte_rate),
                      sample_frames_per_second=round(frame_rate, 3), utilization=round(load, 5))
        if self.baud:
            result["baud"] = self.baud
        else:
            result.update(speed_hz=self.speed_hz, poll_us=self.poll_us,
                          max_frames_per_second=round(self.polls_per_second * max_groups, 3),
                          max_group_hz=round(self.polls_per_second, 3))
        return result


class LinkMeter:
    """Ten 100 ms buckets. Reads stay bounded even when SPI is continuously busy."""

    def __init__(self):
        self._buckets = deque(maxlen=10)
        self._lock = Lock()

    def record(self, *, rx=0, tx=0, frames=0, slots=0):
        with self._lock:
            tick = time.monotonic_ns() // 100_000_000
            if not self._buckets or self._buckets[-1][0] != tick:
                self._buckets.append([tick, 0, 0, 0, 0])
            row = self._buckets[-1]
            row[1] += rx
            row[2] += tx
            row[3] += frames
            row[4] += slots

    def snapshot(self):
        with self._lock:
            cutoff = time.monotonic_ns() // 100_000_000 - 10
            while self._buckets and self._buckets[0][0] <= cutoff:
                self._buckets.popleft()
            return dict(rx_bytes_per_second=sum(row[1] for row in self._buckets),
                        tx_bytes_per_second=sum(row[2] for row in self._buckets),
                        rx_frames_per_second=sum(row[3] for row in self._buckets),
                        spi_slots_per_second=sum(row[4] for row in self._buckets))
