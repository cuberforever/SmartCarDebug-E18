"""One exclusive serial session with v2 group sampling."""

import asyncio
from collections import Counter, deque
from itertools import groupby
import os
import struct
import threading
from uuid import uuid4

import serial
from serial.tools import list_ports

from . import agent_protocol as wire
from .images import ImageAssembler
from .chip_profile import RT1064, serial_profile


def ports():
    return [
        dict(port=p.device, name=p.description, vid=p.vid, pid=p.pid, serial_number=p.serial_number,
             location=p.location, stable_id=stable_id(p))
        for p in list_ports.comports()
    ]


def stable_id(port):
    return f"{port.vid}:{port.pid}:{port.serial_number or port.location or port.device}"


class Rejected(ValueError):
    def __init__(self, command, status):
        self.status = status
        super().__init__(f"Agent {command}: {wire.STATUS_NAMES.get(status, status)}")


class SerialTransport:
    protocol = 2

    def __init__(self, device, baud):
        self.path = device
        self.baud = baud
        self.loop = asyncio.get_running_loop()
        self.serial = None
        self.worker = None
        self.online = False
        self.slots, self.min_period, self.max_groups = 0, 1, 0
        self.build_id, self.boot_id = None, None
        self.profile = serial_profile()
        self.arch, self.endian, self.bits = self.profile.arch, "little", 32
        self.session = uuid4().hex
        self.counters = Counter()
        self.generation = int(self.session[:8], 16)
        self.sequence = 0
        self.current = {}
        self.active = {}
        self.pending = {}
        self.received = deque(maxlen=8192)
        self.closed = threading.Event()
        self.group_sequences = {}
        self.command_lock = asyncio.Lock()
        self.heartbeat = None
        self.close_lock = asyncio.Lock()
        self.image_supported = False
        self.features = 0
        self.firmware_stats = {}
        self.log_stats = {}
        self.log_generation = None
        self.log_observing = False
        self.log_rules_lock = asyncio.Lock()
        self.log_received = deque(maxlen=256)
        self.image_assembler = ImageAssembler()
        self.latest_image = None

    def _open(self):
        connection = serial.Serial(self.path, self.baud, timeout=0.025, write_timeout=0.25,
                                   exclusive=True if os.name != "nt" else None)
        try:
            if self.profile is RT1064:
                wire.wake_cdc_port(connection)
        except BaseException:
            connection.close()
            raise
        return connection

    async def connect(self):
        self.serial = await asyncio.to_thread(self._open)
        self.online = True
        self.counters["open"] += 1
        self.worker = threading.Thread(target=self._read, daemon=True, name=f"serial:{self.path}")
        self.worker.start()
        try:
            await self._handshake()
            self.heartbeat = asyncio.create_task(self._keepalive())
        except BaseException:
            await self.close()
            raise
        return self

    async def _handshake(self):
        try:
            frame = await self.command(wire.CMD_HELLO, expect=wire.CMD_CAPS)
        except TimeoutError as exc:
            raise ValueError("设备没有响应 v2 直握手，请检查串口并更新 MCU 固件") from exc
        if len(frame) != wire.CAPS.size:
            raise ValueError("Agent v2 能力帧长度错误")
        bits, endian, widths, flags, minimum, count, maximum, build, boot = wire.CAPS.unpack(frame)
        if bits != 32 or endian > 1 or widths & 7 != 7 or not 1 <= (flags & 15) <= 4 or not 1 <= count <= 32:
            raise ValueError("Agent v2 能力不受当前网关支持")
        if not 1 <= minimum or maximum < 168:
            raise ValueError("Agent v2 帧长或周期能力不受支持")
        if self.profile.build_id and build.hex() != self.profile.build_id:
            raise ValueError("端口配置与设备 build_id 不匹配")
        self.endian, self.bits = ("little", "big")[endian], bits
        self.slots, self.min_period, self.max_groups = count, minimum, flags & 15
        self.image_supported = bool(flags & 16)
        self.build_id, self.boot_id = (build.hex() if any(build) else None), f"{boot:016x}"
        if flags & wire.CAPS_EXTENDED:
            extra = await self.command(wire.CMD_CAPS_EXT, expect=wire.CMD_CAPS_EXT)
            if len(extra) != wire.CAPS_EXT.size:
                raise ValueError("Agent 扩展能力帧长度错误")
            self.features, = wire.CAPS_EXT.unpack(extra)

    def _read(self):
        decoder = wire.CobsDecoder(wire.HEADER_SIZE + wire.V2_PAYLOAD)
        try:
            while not self.closed.is_set():
                data = self.serial.read(self.serial.in_waiting or 1)
                if data:
                    self.loop.call_soon_threadsafe(self._receive, decoder.feed(data))
        except (OSError, serial.SerialException):
            if not self.closed.is_set():
                self.loop.call_soon_threadsafe(self._lost)

    def _lost(self):
        self.online = False
        for _, _, _, future in self.pending.values():
            if not future.done():
                future.set_exception(ConnectionError("串口已断开"))

    def _receive(self, frames):
        if not self.online:
            return
        for raw in frames:
            frame = wire.parse_frame(raw)
            if frame is None or frame.version != self.protocol:
                continue
            if frame.command == wire.CMD_GROUP_SAMPLE:
                self._group_sample(frame.payload)
            elif frame.command == wire.CMD_LOG_EVENT and self.features & wire.FEATURE_LOG:
                self._receive_log(frame.payload)
            elif frame.command == 17 and self.image_supported:
                image = self.image_assembler.feed(frame.payload)
                if image:
                    self.latest_image = image
                self.counters["image_drops"] = self.image_assembler.drops
            else:
                self._reply(frame)

    def _reply(self, frame):
        response = self.pending.get(frame.sequence)
        if not response:
            return
        command, expected, allowed, future = response
        if future.done():
            return
        if frame.command == wire.CMD_ACK and len(frame.payload) == 2 and frame.payload[0] == command:
            status = frame.payload[1]
            if status not in allowed:
                future.set_exception(Rejected(command, status))
            elif expected is None:
                future.set_result(frame.payload)
        elif expected is not None and frame.command == expected:
            future.set_result(frame.payload)

    def _append(self, variable, sequence, micros, data):
        if len(self.received) == self.received.maxlen:
            self.counters["gateway_drops"] += 1
        self.received.append((variable.key, sequence, micros, variable.decode(data, self.endian)))

    def _group_sample(self, payload):
        if len(payload) < wire.GROUP_SAMPLE.size:
            return
        group, generation, sequence, micros = wire.GROUP_SAMPLE.unpack_from(payload)
        mapped = self.active.get(group)
        if not mapped or mapped[0] != generation:
            return
        _, fields = mapped
        if len(payload) != wire.GROUP_SAMPLE.size + sum(field.size for field in fields):
            return
        previous = self.group_sequences.get((group, generation))
        if previous is not None:
            delta = (sequence - previous) & 0xFFFFFFFF
            if delta == 0 or delta >= 0x80000000:
                return
            self.counters["sample_gaps"] += delta - 1
        self.group_sequences[(group, generation)] = sequence
        offset = wire.GROUP_SAMPLE.size
        for variable in fields:
            end = offset + variable.size
            self._append(variable, sequence, micros, payload[offset:end])
            offset = end

    async def command(self, command, payload=b"", *, expect=None, allowed=frozenset({0}), timeout=0.75):
        async with self.command_lock:
            if not self.online:
                raise ConnectionError("串口已断开")
            self.sequence = (self.sequence + 1) & 0xFFFF
            request = self.sequence
            future = self.loop.create_future()
            self.pending[request] = (command, expect, allowed, future)
            data = wire.build_frame(command, request, payload, version=self.protocol)
            self.counters[command] += 1
            try:
                if await asyncio.to_thread(self.serial.write, data) != len(data):
                    raise ConnectionError("串口未完整写入")
                return await asyncio.wait_for(future, timeout)
            finally:
                self.pending.pop(request, None)
                if not future.done():
                    future.cancel()

    async def configure_logs(self, *, build_id, generation, sites):
        """Apply numeric rules from an already verified build-specific log index."""
        if not self.features & wire.FEATURE_LOG:
            raise ValueError("固件不支持 LOG")
        if not self.build_id or self.build_id != build_id:
            raise ValueError("日志目录与运行固件不匹配")
        if type(generation) is not int or not 0 < generation <= 0xFFFFFFFF:
            raise ValueError("无效日志配置代次")
        sites = [tuple(site) for site in sites]
        if len(sites) > wire.LOG_CAPACITY:
            raise ValueError("日志调用点数量超过固件容量")
        if any(len(site) != 5 for site in sites):
            raise ValueError("无效日志调用点配置")
        if len({site[:2] for site in sites}) != len(sites) or len({site[2] for site in sites}) != len(sites):
            raise ValueError("日志配置含重复调用点或 ID")
        try:
            packed = [wire.LOG_RULE.pack(*site) for site in sites]
        except (TypeError, struct.error) as exc:
            raise ValueError("无效日志调用点配置") from exc
        async with self.log_rules_lock:
            if self.log_generation == generation:
                raise ValueError("日志配置代次已生效")
            maximum = (wire.V2_PAYLOAD - wire.LOG_SET_HEADER.size) // wire.LOG_RULE.size
            try:
                for offset in range(0, len(packed) or 1, maximum):
                    header = wire.LOG_SET_HEADER.pack(generation, len(packed), offset)
                    await self.command(wire.CMD_LOG_SET, header + b"".join(packed[offset:offset + maximum]))
            except (OSError, TimeoutError):
                self.log_generation = None
                self.log_observing = False
                self.log_received.clear()
                raise
            self.log_generation = generation
            self.log_observing = bool(packed)
            self.log_received.clear()

    def _receive_log(self, payload):
        if not wire.LOG_EVENT.size <= len(payload) <= wire.LOG_EVENT.size + wire.LOG_BODY:
            return
        generation, sequence, micros, site_id, flags = wire.LOG_EVENT.unpack_from(payload)
        if generation != self.log_generation or not site_id or flags & ~1:
            return
        if len(self.log_received) == self.log_received.maxlen:
            self.counters["gateway_log_drops"] += 1
        text = payload[wire.LOG_EVENT.size:].decode("utf-8", errors="replace")
        self.log_received.append((self.boot_id, generation, sequence, micros, site_id, bool(flags & 1), text))

    def logs(self):
        records = list(self.log_received)
        self.log_received.clear()
        return records

    async def refresh_log_stats(self):
        if not self.features & wire.FEATURE_LOG:
            raise ValueError("固件不支持 LOG")
        payload = await self.command(wire.CMD_LOG_STATS, expect=wire.CMD_LOG_STATS, timeout=0.25)
        try:
            fields = ("capacity", "formatted", "sent", "queue_drops", "rate_limited", "truncated", "peak_depth")
            self.log_stats = dict(zip(fields, wire.LOG_STATS.unpack(payload)))
        except struct.error as exc:
            raise ValueError("无效日志统计应答") from exc
        return self.log_stats

    async def _keepalive(self):
        next_ping = self.loop.time() + 2
        while self.online:
            await asyncio.sleep(1 if self.log_observing else 2)
            if not self.online:
                return
            if self.loop.time() >= next_ping:
                try:
                    await self.command(wire.CMD_PING)
                except (OSError, Rejected, TimeoutError):
                    self._lost()
                    return
                next_ping = self.loop.time() + 2
                if self.features & wire.FEATURE_STATS:
                    await self.refresh_firmware_stats()
            if self.log_observing:
                try:
                    await self.refresh_log_stats()
                except (OSError, ValueError, TimeoutError):
                    self.counters["log_stats_errors"] += 1

    async def refresh_firmware_stats(self):
        try:
            payload = await self.command(wire.CMD_STATS, expect=wire.CMD_STATS, timeout=0.15)
            self.firmware_stats = dict(zip(wire.STATS_FIELDS, wire.STATS.unpack(payload)))
        except (OSError, Rejected, TimeoutError, struct.error):
            self.counters["firmware_stats_errors"] += 1

    async def configure(self, desired):
        if desired == self.current:
            return
        if len(desired) > self.slots or any(not self.min_period <= period <= 65535 for _, period in desired.values()):
            raise ValueError("设备不支持此槽数或周期")
        grouped = {period: list(rows) for period, rows in groupby(
            sorted(desired.values(), key=lambda item: (item[1], item[0].key)), key=lambda item: item[1])}
        if len(grouped) > self.max_groups:
            raise ValueError("超过设备周期组容量")
        previous = dict(self.current)
        try:
            await self._configure_groups(grouped)
        except (OSError, TimeoutError):
            self._lost()
            raise
        except Rejected:
            original = {}
            for variable, period in previous.values():
                original.setdefault(period, []).append((variable, period))
            try:
                await self._configure_groups(original)
            except (OSError, TimeoutError, Rejected):
                self._lost()
            raise
        self.current = dict(desired)

    async def _configure_groups(self, grouped):
        for group in tuple(self.active):
            await self.command(wire.CMD_GROUP_CLEAR, bytes([group]))
            self.active.pop(group)
        self.group_sequences.clear()
        self.received.clear()
        self.generation = (self.generation % 0xFFFFFFFF) + 1
        for group, (period, variables) in enumerate(grouped.items()):
            fields = [variable for variable, _ in variables]
            data = wire.GROUP_SET.pack(group, self.generation, period, len(fields))
            data += b"".join(struct.pack("<IB", field.address, field.size) for field in fields)
            await self.command(wire.CMD_GROUP_SET, data)
            self.active[group] = (self.generation, fields)

    def samples(self):
        samples = list(self.received)
        self.received.clear()
        return samples

    async def image_control(self, enabled):
        if self.image_supported:
            await self.command(16, bytes([30 if enabled else 0]))
            if not enabled:
                self.latest_image = None
                self.image_assembler = ImageAssembler()

    def image(self):
        image, self.latest_image = self.latest_image, None
        return image

    async def write(self, variable, data, endian):
        payload = struct.pack("<IB", variable.address, variable.size)
        await self.command(wire.CMD_WRITE, payload + data)
        seen = await self.read(variable, endian)
        if seen != data:
            raise ValueError("设备读回值与确认值不同")
        return variable.decode(seen, endian)

    async def read(self, variable, endian):
        payload = struct.pack("<IB", variable.address, variable.size)
        data = await self.command(wire.CMD_READ, payload, expect=wire.CMD_READ_VALUE)
        if len(data) != variable.size:
            raise ValueError("设备读回字节数错误")
        return data

    async def boot_entries(self):
        if not self.features & wire.FEATURE_PARAM_LIST or not self.build_id:
            raise ValueError("当前固件不支持查询 Flash 列表")
        build = self.build_id
        payload = await self.command(wire.CMD_PARAM_LIST, expect=wire.CMD_PARAM_LIST)
        return wire.parse_param_list(payload, build, self.profile)

    async def remove_parameter(self, variable, expected, build):
        if not self.features & wire.FEATURE_PARAM_LIST or self.build_id != build or len(expected) != variable.size:
            raise ValueError("Flash 删除目标无效")
        payload = bytes.fromhex(build) + struct.pack("<IB", variable.address, variable.size) + expected
        await self.command(wire.CMD_PARAM_REMOVE, payload, timeout=2)

    async def persist(self, variable, data):
        if not self.features & wire.FEATURE_PARAM_FLASH:
            raise ValueError("当前固件不支持保存参数到 Flash")
        await self.command(wire.CMD_PERSIST, struct.pack("<IB", variable.address, variable.size) + data, timeout=2)

    async def close(self):
        async with self.close_lock:
            self.closed.set()
            if self.heartbeat:
                self.heartbeat.cancel()
            self._lost()
            if self.serial:
                await asyncio.to_thread(self.serial.close)
                self.serial = None
            if self.worker:
                await asyncio.to_thread(self.worker.join, 0.5)
                self.worker = None
