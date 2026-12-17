"""Send selected samples to a local VOFA+ UDP receiver as JustFloat frames."""

from itertools import groupby
import math
import socket
import struct


class VofaOutput:
    def __init__(self):
        self.socket = None
        self.device = None

    def start(self, unit, keys, port, period_ms=20):
        if type(port) is not int or not 1024 <= port <= 65535:
            raise ValueError("UDP 端口须在 1024–65535 之间")
        if type(period_ms) is not int or not 1 <= period_ms <= 65535:
            raise ValueError("VOFA 采样周期须为 1–65535 ms")
        if not isinstance(keys, list) or not 1 <= len(keys) <= 32 or not all(isinstance(k, str) for k in keys):
            raise ValueError("请选择 1–32 个正在采样的变量")
        if len(set(keys)) != len(keys):
            raise ValueError("VOFA 波形变量重复")
        variables = [unit.variable(key) for key in keys]
        sender = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sender.setblocking(False)
        self.close()
        self.socket = sender
        self.device = unit.key
        self.session = unit.backend.session
        self.index = unit.index["digest"]
        self.port = port
        self.period_ms = period_ms
        self.channels = variables
        self.keys = set(keys)
        self.values = {}
        self.source_us = -1
        self.sent = self.dropped = 0
        self.frame = struct.Struct(f"<{len(keys) + 1}f4s")
        return self.status()

    def status(self):
        if self.socket is None:
            return {"active": False}
        return dict(active=True, device_id=self.device, port=self.port, sent=self.sent, dropped=self.dropped,
                    channels=["source_s", *(variable.name for variable in self.channels)],
                    keys=[variable.key for variable in self.channels], period_ms=self.period_ms)

    def check_device(self, unit):
        if not unit or not unit.backend.online or unit.backend.session != self.session or (
                unit.index or {}).get("digest") != self.index:
            self.close()

    def feed(self, unit, samples):
        if unit.key != self.device:
            return
        rows = sorted((row for row in samples if row[0] in self.keys), key=lambda row: row[2])
        for source_us, group in groupby(rows, key=lambda row: row[2]):
            if source_us < self.source_us:
                continue
            self.values.update((key, value) for key, _, _, value in group if math.isfinite(value))
            if source_us == self.source_us or len(self.values) != len(self.keys):
                continue
            self.source_us = source_us
            try:
                payload = self.frame.pack(source_us / 1e6, *(self.values[var.key] for var in self.channels),
                                          b"\x00\x00\x80\x7f")
                self.socket.sendto(payload, ("127.0.0.1", self.port))
                self.sent += 1
            except (OSError, OverflowError):
                self.dropped += 1

    def close(self):
        if self.socket is not None:
            self.socket.close()
            self.socket = None
            self.device = None
