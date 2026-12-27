"""Linux SPI controller for a continuous, full-duplex Agent v2 session.

One CS assertion carries one 512-byte slot in each direction. An application
command is clocked out once. Later idle slots collect its ACK, other replies
and unsolicited samples without replaying a write or operator action.
"""

from __future__ import annotations

import asyncio
from concurrent.futures import Future
from dataclasses import dataclass, field
import os
import queue
import sys
import threading
import time

from . import agent_protocol as wire
from .agent_transport import McuTransport
from .link_budget import LinkBudget
from .spi_transport import (
    SPI_SLOT_HEADER_SIZE, SPI_SLOT_REQUEST, SPI_SLOT_RESPONSE,
    SpiConfig, SpiFramingError, SpidevBackend, decode_slot, encode_slot,
)


class _ExclusiveSpidev(SpidevBackend):
    """Serialize cooperating gateways for the lifetime of the actual driver."""

    _lock_fd = None

    def open(self, config):
        if not sys.platform.startswith("linux"):
            raise OSError("SPI 仅支持 Linux Edge 的 spidev 设备")
        import fcntl

        self._lock_fd = os.open(config.device_path, os.O_RDWR | os.O_CLOEXEC | os.O_NOFOLLOW)
        try:
            fcntl.flock(self._lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise OSError(f"{config.device_path} 正由其他网关使用") from exc
        super().open(config)

    def close(self):
        try:
            super().close()
        finally:
            fd, self._lock_fd = self._lock_fd, None
            if fd is not None:
                os.close(fd)


def response_frames(raw):
    """Reject a bad slot atomically. No partial frame survives a CS boundary."""
    slot = decode_slot(raw, expected_kind=SPI_SLOT_RESPONSE)
    payload = slot.payload
    if slot.more or any(raw[SPI_SLOT_HEADER_SIZE + len(payload):]):
        raise SpiFramingError("SPI 流模式不接受分片或非零填充")
    if not payload:
        return slot.sequence, []
    if payload[-1] != 0:
        raise SpiFramingError("SPI 帧缺少结束符")
    frames = []
    for encoded in payload[:-1].split(b"\0"):
        frame = wire.cobs_decode(encoded)
        if not frame or wire.parse_frame(frame) is None:
            raise SpiFramingError("SPI 槽包含损坏的 Agent v2 帧")
        frames.append(frame)
    return slot.sequence, frames


@dataclass
class _Transfer:
    payload: bytes
    deadline: float | None
    done: Future = field(default_factory=Future)


class SpiAgentTransport(McuTransport):
    """The worker exclusively owns both the bus and the driver lifetime."""

    transport = "spi"
    IO_TIMEOUT = 0.75
    MAX_BAD_SLOTS = 8

    def __init__(self, bus, *, target=None, backend=None):
        super().__init__(target)
        self.bus = bus
        self.path = bus.path
        self.budget = LinkBudget.spi(bus.speed_hz, bus.poll_us)
        self._driver = backend if backend is not None else _ExclusiveSpidev()
        self._driver_config = SpiConfig(bus=bus.bus, device=bus.device, mode=bus.mode,
                                        speed_hz=bus.speed_hz, retries=0)
        self._stop = threading.Event()
        self._opened = Future()
        self._out = queue.Queue(maxsize=1)
        self._worker = None
        # Avoid matching the previous process's pending replies after a restart.
        self.sequence = int(self.session[4:8], 16)

    async def _open_link(self):
        self._worker = threading.Thread(target=self._run, daemon=True, name=f"spi:{self.path}")
        self._worker.start()
        await asyncio.wait_for(asyncio.wrap_future(self._opened), 2)

    async def _send(self, data, *, deadline=None):
        if self._stop.is_set() or not self.online:
            raise ConnectionError("SPI 连接已断开")
        tx = _Transfer(data, deadline)
        try:
            self._out.put_nowait(tx)
        except queue.Full as exc:
            raise ConnectionError("SPI 发送槽仍被占用") from exc
        try:
            await asyncio.wait_for(asyncio.wrap_future(tx.done), self.IO_TIMEOUT)
        except (asyncio.CancelledError, TimeoutError):
            # A stalled ioctl cannot be safely interrupted or retried. The
            # worker retains the exclusive lock until the kernel returns.
            tx.done.cancel()
            self._lost()
            raise

    def _fail(self, reason):
        self.last_error = reason
        self._lost()

    def _lost(self):
        self._stop.set()
        super()._lost()

    async def _close_link(self):
        self._stop.set()
        if self._worker and self._worker.is_alive():
            await asyncio.to_thread(self._worker.join, 0.25)

    def _run(self):
        if not self._opened.set_running_or_notify_cancel():
            return
        try:
            self._driver.open(self._driver_config)
            self._opened.set_result(None)
            self._pump()
        except Exception as exc:
            failure = ConnectionError(f"SPI {self.path} 连接失败：{exc}")
            if not self._opened.done():
                self._opened.set_exception(failure)
            elif not self._stop.is_set() and not self.loop.is_closed():
                self.counters["spi_io_errors"] += 1
                self.loop.call_soon_threadsafe(self._fail, str(failure))
        finally:
            self._stop.set()
            try:
                queued = self._out.get_nowait()
            except queue.Empty:
                pass
            else:
                if queued.done.set_running_or_notify_cancel():
                    queued.done.set_exception(ConnectionError("SPI 连接已断开"))
            self._driver.close()

    def _exchange(self, sequence, tx):
        # _send serializes commands. Empty polls must never repeat the most
        # recent payload, including when a response has a bad CRC.
        if tx is not None and not tx.done.set_running_or_notify_cancel():
            return None
        try:
            slot = encode_slot(SPI_SLOT_REQUEST, sequence, tx.payload if tx else b"")
            if self._stop.is_set() or not self.online:
                raise ConnectionError("SPI 连接已断开")
            if tx and tx.deadline is not None and time.monotonic() >= tx.deadline:
                tx.done.set_exception(ValueError("解锁已过期，请重新解锁"))
                return None
            raw = self._driver.xfer(slot)
        except Exception as exc:
            if tx:
                tx.done.set_exception(ConnectionError(f"SPI 传输失败：{exc}"))
            raise
        if tx:
            tx.done.set_result(None)
        return raw

    def _pump(self):
        seq = int(self.session[:4], 16)
        previous = None
        bad = 0
        first = True
        gap = self.bus.poll_us / 1_000_000
        while not self._stop.is_set():
            try:
                tx = self._out.get(timeout=0.05 if first else 0)
            except queue.Empty:
                if first:
                    continue
                tx = None
            raw = self._exchange(seq, tx)
            if raw is None:
                continue
            ready_at = time.monotonic() + gap
            seq = (seq + 1) & 0xFFFF
            self.counters["spi_slots"] += 1
            rx = 0
            frames = []
            if first:
                # The first MISO slot was prepared before our HELLO.
                first = False
            else:
                try:
                    number, frames = response_frames(raw)
                    if previous is not None:
                        delta = (number - previous) & 0xFFFF
                        if delta == 0 or delta >= 0x8000:
                            raise SpiFramingError("SPI 槽序号重复或倒退", kind="sequence")
                        if delta > 1:
                            self.counters["spi_gaps"] += delta - 1
                    previous = number
                    bad = 0
                    if frames:
                        rx = int.from_bytes(raw[8:10], "little")
                except SpiFramingError as exc:
                    frames = []
                    self.counters["spi_" + ("sequence_errors" if exc.kind == "sequence" else exc.counter)] += 1
                    bad += 1
                    if bad >= self.MAX_BAD_SLOTS:
                        raise ConnectionError("SPI 连续收到无效响应，请检查接线、时钟和间隔") from exc
            # Count application traffic, excluding the header and idle padding.
            self.meter.record(rx=rx, tx=len(tx.payload) if tx else 0, frames=len(frames), slots=1)
            if frames and not self._stop.is_set():
                self.loop.call_soon_threadsafe(self._receive, frames)
            remaining = ready_at - time.monotonic()
            if remaining > 0:
                self._stop.wait(remaining)
