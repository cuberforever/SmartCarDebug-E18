"""Exclusive serial byte stream for an Agent v2 session."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
import re
import sys
import threading
import time

import serial
from serial.tools import list_ports

from . import agent_protocol as wire
from .agent_transport import AgentTransport, Rejected
from .chip_profile import serial_profile

__all__ = ["SerialTransport", "Rejected", "ports", "stable_id", "resolve_port"]


def ports():
    return [
        dict(port=p.device, name=p.description, vid=p.vid, pid=p.pid, serial_number=p.serial_number,
             location=p.location, stable_id=stable_id(p))
        for p in list_ports.comports()
    ]


def stable_id(port):
    return f"{port.vid}:{port.pid}:{port.serial_number or port.location or port.device}"


def configured_tty(path):
    """Resolve only a configured Linux serial node, without toggling its lines."""
    if not sys.platform.startswith("linux") or not os.path.isabs(path):
        return None
    canonical = os.path.realpath(path)
    if (re.fullmatch(r"/dev/(?:tty[A-Za-z][A-Za-z0-9_.-]*[0-9]|pts/[0-9]+|rfcomm[0-9]+)", canonical)
            and Path(canonical).is_char_device()):
        return canonical
    return None


def resolve_port(entries, port_id, path, *, configured=False):
    """Preserve Host identity checks. Only Edge can use a fixed non-USB UART."""
    matches = [p for p in entries if p["stable_id"] == port_id and (not path or p["port"] == path)]
    if configured and path and not matches:
        canonical = os.path.realpath(path)
        matches = [p for p in entries if os.path.realpath(p["port"]) == canonical]
        if not matches and (tty := configured_tty(path)):
            return {"port": tty, "name": path, "stable_id": "configured:" + path}
    if len(matches) != 1:
        raise ValueError("请选择唯一且仍存在的串口")
    return matches[0]


class SerialTransport(AgentTransport):
    transport = "usb_cdc"

    def __init__(self, device, baud, *, target=None):
        super().__init__()
        if target is None:
            target = serial_profile()
        elif "SMARTCAR_PORT_PROFILE" in os.environ:
            raise ValueError("请在 SMARTCAR_PORT_PROFILE 与 [serial_target] 中只指定一种芯片配置")
        self.target = target
        self.expected_build_id = target.build_id
        self.arch = target.arch
        self.path = device
        self.baud = baud
        self.serial = None
        self.worker = None
        self.closed = threading.Event()

    @property
    def profile(self):
        return self.target

    def validate_variable(self, variable, write=False):
        if not self.target.allows(variable.address, variable.size):
            raise ValueError("变量地址不在目标 Agent 的允许区间")

    def _open(self):
        connection = serial.Serial(self.path, self.baud, timeout=0.025, write_timeout=0.25,
                                   exclusive=True if os.name != "nt" else None)
        try:
            if self.target.wake_cdc:
                wire.wake_cdc_port(connection)
        except BaseException:
            connection.close()
            raise
        return connection

    async def _open_link(self):
        # Closing the task during CDC wake-up must not leak the exclusive port.
        opening = asyncio.create_task(asyncio.to_thread(self._open))
        try:
            self.serial = await asyncio.shield(opening)
        except asyncio.CancelledError:
            self.serial = await opening
            raise
        self.worker = threading.Thread(target=self._read, args=(self.serial,),
                                       daemon=True, name=f"serial:{self.path}")
        self.worker.start()

    async def _send(self, data, *, deadline=None):
        connection = self.serial

        def write_once():
            # Executor congestion must never turn an expired unlock into a
            # late trigger. Check again on the actual serial writer thread.
            if self.closed.is_set() or not self.online or connection is None:
                raise ConnectionError("设备连接已断开")
            if deadline is not None and time.monotonic() >= deadline:
                raise ValueError("解锁已过期，请重新解锁")
            if connection.write(data) != len(data):
                raise ConnectionError("串口未完整写入")

        await asyncio.to_thread(write_once)

    def _read(self, connection):
        decoder = wire.CobsDecoder()
        try:
            while not self.closed.is_set():
                data = connection.read(connection.in_waiting or 1)
                if data and (frames := decoder.feed(data)):
                    self.loop.call_soon_threadsafe(self._receive, frames)
        except (OSError, serial.SerialException):
            if not self.closed.is_set():
                self.loop.call_soon_threadsafe(self._lost)

    async def _close_link(self):
        self.closed.set()
        if self.worker:
            # Never close the descriptor while pyserial's POSIX read is using
            # it. cancel_read wakes the worker, or the 25 ms timeout does.
            cancel_read = getattr(self.serial, "cancel_read", None)
            if cancel_read:
                try:
                    cancel_read()
                except (OSError, serial.SerialException):
                    pass
            await asyncio.to_thread(self.worker.join, 0.5)
            self.worker = None
        if self.serial:
            await asyncio.to_thread(self.serial.close)
            self.serial = None
