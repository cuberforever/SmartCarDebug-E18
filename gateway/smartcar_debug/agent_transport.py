"""One Agent v2 session for USB CDC, UART, SPI and local applications.

Transports own byte I/O only. Framing, response correlation, negotiation,
sampling, logs and once-only commands have a single implementation.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
import os
import asyncio
from collections import Counter, deque
from dataclasses import dataclass
from itertools import groupby
import struct
import time
from uuid import uuid4

from . import agent_protocol as wire
from .chip_profile import serial_profile
from .link_budget import LinkMeter
from .images import ImageAssembler
from .index import Variable


class Rejected(ValueError):
    def __init__(self, command, status):
        self.status = status
        super().__init__(f"Agent {command}: {wire.STATUS_NAMES.get(status, status)}")


@dataclass
class _SampleGroup:
    period: int
    generation: int
    fields: tuple[Variable, ...]
    payload_size: int
    sequence: int | None = None


def _grouped(desired):
    rows = sorted(desired.values(), key=lambda item: (item[1], item[0].key))
    return {period: tuple(var for var, _ in items) for period, items in groupby(rows, key=lambda item: item[1])}


class AgentTransport(ABC):
    protocol = wire.PROTOCOL_VERSION
    expected_build_id = None
    budget = None

    @property
    def link_budget(self):
        if self.budget is None:
            return None
        return self.budget.describe(_grouped(self.current), max_groups=self.max_groups or 4)

    def __init__(self):
        self.loop = asyncio.get_running_loop()
        self.online = False
        self.slots, self.min_period, self.max_groups = 0, 1, 0
        self.build_id, self.boot_id = None, None
        self.arch, self.endian, self.bits = None, "little", 32
        self.session = uuid4().hex
        self.counters = Counter()
        self.generation = int(self.session[:8], 16)
        self._wire_generation = self.generation
        self.sequence = 0
        self.trigger_sequence = 0
        self.current = {}
        self.active: dict[int, _SampleGroup] = {}
        self.pending = {}
        self.received = deque(maxlen=8192)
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

    @abstractmethod
    async def _open_link(self):
        """Open one byte stream and arrange delivery into _receive()."""

    @abstractmethod
    async def _send(self, data: bytes, *, deadline=None):
        """Send the entire frame once, or raise on a short write."""

    @abstractmethod
    async def _close_link(self):
        """Idempotently stop receive work and release the stream."""

    @abstractmethod
    def validate_variable(self, variable, write=False):
        """Reject requests outside the target-specific memory policy."""

    async def connect(self):
        try:
            await self._open_link()
            self.online = True
            self.counters["open"] += 1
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
            if self.budget and self.budget.baud:
                raise ValueError("UART 握手失败，请核对波特率、8N1、接线及固件 UART CRC 模式") from exc
            raise ValueError("设备没有响应 v2 直握手，请检查连接和 Agent 版本") from exc
        if len(frame) != wire.CAPS.size:
            raise ValueError("Agent v2 能力帧长度错误")
        bits, endian, widths, flags, minimum, count, maximum, build, boot = wire.CAPS.unpack(frame)
        if bits != 32 or endian > 1 or widths & 7 != 7 or not 1 <= (flags & 15) <= 4 or not 1 <= count <= 32:
            raise ValueError("Agent v2 能力不受当前网关支持")
        if not 1 <= minimum or maximum < 168:
            raise ValueError("Agent v2 帧长或周期能力不受支持")
        if self.expected_build_id and self.expected_build_id != build.hex():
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

    def _lost(self):
        self.online = False
        for _, _, _, future in self.pending.values():
            if not future.done():
                future.set_exception(ConnectionError(getattr(self, "last_error", "") or "设备连接已断开"))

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
        if not mapped or mapped.generation != generation or len(payload) != mapped.payload_size:
            return
        previous = mapped.sequence
        if previous is not None:
            delta = (sequence - previous) & 0xFFFFFFFF
            if delta == 0 or delta >= 0x80000000:
                return
            self.counters["sample_gaps"] += delta - 1
        mapped.sequence = sequence
        offset = wire.GROUP_SAMPLE.size
        for variable in mapped.fields:
            end = offset + variable.size
            self._append(variable, sequence, micros, payload[offset:end])
            offset = end

    async def command(self, command, payload=b"", *, expect=None, allowed=frozenset({0}),
                      timeout=0.75, deadline=None):
        async with self.command_lock:
            if not self.online:
                raise ConnectionError("设备连接已断开")
            if deadline is not None and time.monotonic() >= deadline:
                raise ValueError("解锁已过期，请重新解锁")
            self.sequence = (self.sequence + 1) & 0xFFFF
            request = self.sequence
            data = wire.build_frame(command, request, payload, version=self.protocol)
            future = self.loop.create_future()
            self.pending[request] = (command, expect, allowed, future)
            self.counters[command] += 1
            try:
                await self._send(data, deadline=deadline)
                if self.budget and self.budget.baud:
                    # pyserial.write can finish before bytes leave the FIFO.
                    # Keep the usual processing timeout plus physical wire time.
                    reply = wire.MAX_FRAME + 3 if expect is not None else 10
                    timeout += (len(data) + reply + 2 * wire.UART_CRC_SIZE) * 10 / self.budget.baud
                return await asyncio.wait_for(future, timeout)
            finally:
                self.pending.pop(request, None)
                if not future.done():
                    future.cancel()
                elif not future.cancelled():
                    # Losing the link during _send can fail both the write and
                    # the pending reply. Consume the latter on every exit path.
                    future.exception()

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
        for variable, _ in desired.values():
            self.validate_variable(variable)
        if len(desired) > self.slots or any(not self.min_period <= period <= 65535 for _, period in desired.values()):
            raise ValueError("设备不支持此槽数或周期")
        grouped = _grouped(desired)
        if len(grouped) > self.max_groups:
            raise ValueError("超过设备周期组容量")
        if self.budget:
            # All consumers have been merged by now. Check before clearing any
            # live group so an invalid plan cannot disturb the active stream.
            self.budget.describe(grouped, max_groups=self.max_groups, check=True)
        try:
            await self._configure_groups(grouped)
        except (OSError, TimeoutError, asyncio.CancelledError):
            # A lost ACK leaves the device state unknown. Re-negotiate on a new
            # connection instead of replaying a possibly applied configuration.
            self._lost()
            raise
        except Rejected:
            try:
                await self._configure_groups(_grouped(self.current))
            except (OSError, TimeoutError, Rejected, asyncio.CancelledError):
                self._lost()
                raise
            raise
        self.current = dict(desired)
        # Only a successfully applied plan advances the public stream epoch.
        # A rollback can still use fresh per-group wire IDs to reject late data.
        self.generation = self._wire_generation

    async def _configure_groups(self, grouped):
        # A group that did not change keeps its wire ID, generation, sequence
        # and MCU deadline. The gateway epoch still changes for the new plan.
        pending = dict(grouped)
        changed = []
        keep_keys = set()
        for slot, old in self.active.items():
            if pending.get(old.period) == old.fields:
                pending.pop(old.period)
                keep_keys.update(field.key for field in old.fields)
            else:
                changed.append(slot)
        if not pending and not changed:
            return

        # GROUP_SET replaces one slot atomically. When several groups change,
        # free their old capacity first so intermediate plans fit the MCU.
        replace = len(changed) == len(pending) == 1
        if not replace:
            for slot in changed:
                await self.command(wire.CMD_GROUP_CLEAR, bytes([slot]))
                del self.active[slot]
        free = changed if replace else [i for i in range(self.max_groups) if i not in self.active]
        self._wire_generation = self._wire_generation % 0xFFFFFFFF + 1
        for slot, (period, fields) in zip(free, pending.items()):
            data = wire.GROUP_SET.pack(slot, self._wire_generation, period, len(fields))
            data += b"".join(struct.pack("<IB", field.address, field.size) for field in fields)
            await self.command(wire.CMD_GROUP_SET, data)
            size = wire.GROUP_SAMPLE.size + sum(field.size for field in fields)
            self.active[slot] = _SampleGroup(period, self._wire_generation, fields, size)
        if self.received:
            self.received = deque((row for row in self.received if row[0] in keep_keys),
                                  maxlen=self.received.maxlen)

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
        self.validate_variable(variable, write=True)
        payload = struct.pack("<IB", variable.address, variable.size)
        await self.command(wire.CMD_WRITE, payload + data)
        seen = await self.read(variable, endian)
        if seen != data:
            raise ValueError("设备读回值与确认值不同")
        return variable.decode(seen, endian)

    async def read(self, variable, endian):
        self.validate_variable(variable)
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
        return wire.parse_param_list(payload, build, target=self.target)

    async def remove_parameter(self, variable, expected, build):
        self.validate_variable(variable, write=True)
        if not self.features & wire.FEATURE_PARAM_LIST or self.build_id != build or len(expected) != variable.size:
            raise ValueError("Flash 删除目标无效")
        payload = bytes.fromhex(build) + struct.pack("<IB", variable.address, variable.size) + expected
        await self.command(wire.CMD_PARAM_REMOVE, payload, timeout=2)

    async def persist(self, variable, data):
        self.validate_variable(variable, write=True)
        if not self.features & wire.FEATURE_PARAM_FLASH:
            raise ValueError("当前固件不支持保存参数到 Flash")
        await self.command(wire.CMD_PERSIST, struct.pack("<IB", variable.address, variable.size) + data, timeout=2)

    async def trigger(self, action_id, *, deadline):
        if not self.features & wire.FEATURE_TRIGGER:
            raise ValueError("设备没有注册触发指令")
        if type(action_id) is not int or not 1 <= action_id <= 255:
            raise ValueError("触发指令编号无效")
        if self.trigger_sequence >= 0xFFFFFFFF:
            raise ValueError("本次会话的触发编号已用尽，请重新连接")
        # Allocate before any await. A missing ACK never makes this id reusable.
        self.trigger_sequence += 1
        request_id = self.trigger_sequence
        payload = wire.TRIGGER.pack(action_id, request_id)
        await self.command(wire.CMD_TRIGGER, payload, deadline=deadline)
        return request_id

    async def close(self):
        async with self.close_lock:
            self._lost()
            if self.heartbeat:
                self.heartbeat.cancel()
                await asyncio.gather(self.heartbeat, return_exceptions=True)
                self.heartbeat = None
            await self._close_link()


class McuTransport(AgentTransport):
    """Physical MCU links share trusted identity and address checks."""

    def __init__(self, target=None):
        super().__init__()
        if target is None:
            target = serial_profile()
        elif "SMARTCAR_PORT_PROFILE" in os.environ:
            raise ValueError("请在 SMARTCAR_PORT_PROFILE 与 [serial_target] 中只指定一种芯片配置")
        self.meter = LinkMeter()
        self.target = target
        self.expected_build_id = target.build_id
        self.arch = target.arch

    @property
    def link_stats(self):
        return self.meter.snapshot()

    @property
    def profile(self):
        return self.target

    def validate_variable(self, variable, write=False):
        if not self.target.allows(variable.address, variable.size):
            raise ValueError("变量地址不在目标 Agent 的允许区间")
