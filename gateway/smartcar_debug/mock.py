"""Two isolated devices with observable physical demand and write counts."""

import asyncio
from collections import Counter, deque
from dataclasses import asdict
import time
from uuid import uuid4

from .index import FORMAT, PARSER, Variable, digest
from .images import mock_image
from .agent_protocol import FEATURE_LOG, FEATURE_PARAM_FLASH, FEATURE_PARAM_LIST, FEATURE_TRIGGER


def demo_index(device_id):
    variables = []
    for i, name in enumerate(("a", "test", "s_fir.numTaps", "speed", "speed_pid.kp")):
        encoding, size = ("float", 4) if name.endswith(".kp") else ("unsigned", 1 if name == "test" else 4)
        variables.append(asdict(Variable(
            digest(["demo.c", name, encoding, size])[:32], name, "demo.c", "demo.c", "global", i + 1,
            0x20000000 + i * 4, size, encoding, encoding, ".data", True, True)))
    index = dict(format=FORMAT, parser=PARSER, artifact=digest(["demo", device_id]),
                 build_id=digest(device_id)[:32], arch="EM_ARM", bits=32, endian="little", variables=variables)
    return dict(index, digest=digest(index))


class MockTransport:
    slots = 32
    min_period = 1
    max_groups = 4
    arch = "EM_ARM"
    endian = "little"
    bits = 32
    protocol = 2
    image_supported = True
    features = FEATURE_LOG | FEATURE_PARAM_FLASH | FEATURE_PARAM_LIST | FEATURE_TRIGGER

    def __init__(self, index, *, clock_ns=time.monotonic_ns):
        self.build_id = index["build_id"]
        self.boot_id = uuid4().hex[:16]
        self.session = uuid4().hex
        self.clock_ns = clock_ns
        self.online = True
        self.counters = Counter(open=1)
        self.current = {}
        self.values = {}
        self.flash_values = {}
        self.flash_data = {}
        self.generation = 0
        self.sequence = 0
        self.sequences = {}
        self.base_ns = self.clock_ns()
        self.drop_next = False
        self.delay_next = False
        self.delayed_sample = None
        self.next_due = {}
        self.image_enabled = False
        self.image_frame = -1
        self.ready_at_ns = self.base_ns
        self.restore_until_ns = self.base_ns
        self.transactions = deque(maxlen=256)
        self.write_faults = {}
        self.log_rules = []
        self.log_generation = 0
        self.log_sequence = 0
        self.log_due = {}
        self.log_stats = {"queue_drops": 0, "rate_limited": 0}
        self.trigger_sequence = 0

    async def trigger(self, action_id, *, deadline):
        """Acknowledge a simulated event without touching the variable map."""
        if not self.online:
            raise ConnectionError("模拟设备离线")
        if time.monotonic() >= deadline:
            raise ValueError("解锁已过期，请重新解锁")
        self.trigger_sequence += 1
        self.transactions.append(("TRIGGER", action_id, self.trigger_sequence))
        self.counters["TRIGGER"] += 1
        return self.trigger_sequence

    async def configure_logs(self, *, build_id, generation, sites):
        if not self.online or build_id != self.build_id:
            raise ValueError("演示设备没有匹配的固件")
        self.log_rules = list(sites)
        self.log_generation = generation
        self.log_due.clear()
        self.counters["LOG_SET"] += 1

    def logs(self):
        if not self.online:
            return []
        now = (self.clock_ns() - self.base_ns) // 1000
        result = []
        for _, _, key, period, _ in self.log_rules:
            if now < self.log_due.get(key, 0):
                continue
            self.log_due[key] = now + period * 1000
            self.log_sequence += 1
            result.append((self.boot_id, self.log_generation, self.log_sequence, now, key, False,
                           f"[演示] speed={now // 20000 % 200}"))
        return result

    def reconnect(self):
        self.close()
        self.trigger_sequence = 0
        self.log_rules.clear()
        self.online = True
        self.session = uuid4().hex
        self.generation += 1
        self.counters["open"] += 1

    def reset(self, *, ready_after_ms=0, restore_window_ms=0):
        self.reconnect()
        self.boot_id = uuid4().hex[:16]
        self.base_ns = self.clock_ns()
        self.ready_at_ns = self.base_ns + ready_after_ms * 1_000_000
        self.restore_until_ns = self.ready_at_ns + restore_window_ms * 1_000_000
        self.values.clear()
        self.sequences.clear()
        self.image_frame = -1

    async def parameter_status(self):
        if not self.online:
            raise ConnectionError("设备离线")
        self.counters["PARAM_STATUS"] += 1
        now = self.clock_ns()
        return dict(boot_id=self.boot_id, ready=now >= self.ready_at_ns,
                    window_open=self.ready_at_ns <= now < self.restore_until_ns)

    def configure(self, desired):
        if not self.online:
            raise ValueError("设备离线")
        if len(desired) > self.slots or len(set(period for _, period in desired.values())) > self.max_groups:
            raise ValueError("超过设备槽位或周期组容量")
        previous = self.current
        self.counters["SUB_ADD"] += len(desired.keys() - previous.keys())
        self.counters["SUB_DEL"] += len(previous.keys() - desired.keys())
        self.counters["SUB_UPDATE"] += sum(desired[k] != previous[k] for k in desired.keys() & previous.keys())
        if desired != previous:
            self.counters["CONFIG"] += 1
            self.generation += 1
            self.next_due = {}
            self.delayed_sample = None
        self.current = dict(desired)

    def value_at(self, variable, source_us):
        if variable.key in self.values:
            return self.values[variable.key]
        if variable.encoding == "float":
            return (source_us // 10_000 % 100) / 10
        return source_us // 20_000 % (1 << (variable.size * 8 - 1))

    def samples(self):
        if not self.online:
            return []
        micros = (self.clock_ns() - self.base_ns) // 1000
        samples = []
        for key, (variable, period) in self.current.items():
            deadline = self.next_due.get(key, micros)
            if micros < deadline:
                continue
            step = period * 1000
            due = (micros - deadline) // step + 1
            self.next_due[key] = deadline + due * step
            previous = self.sequences.get(key, 0)
            for i in range(max(0, due - 64), due):
                if self.drop_next:
                    self.drop_next = False
                    continue
                source_us = deadline + i * step
                sample = (key, previous + i + 1, source_us, self.value_at(variable, source_us))
                if self.delay_next:
                    self.delay_next = False
                    self.delayed_sample = sample
                    continue
                samples.append(sample)
                if self.delayed_sample and key == self.delayed_sample[0]:
                    samples.append(self.delayed_sample)
                    self.delayed_sample = None
            self.sequences[key] = previous + due
        return samples

    async def read(self, variable, endian):
        if not self.online:
            raise ConnectionError("设备离线")
        self.counters["READ"] += 1
        self.transactions.append(("READ", variable.key))
        micros = (self.clock_ns() - self.base_ns) // 1000
        return variable.encode(self.value_at(variable, micros), endian)

    async def write(self, variable, data, endian):
        if not self.online:
            raise ConnectionError("设备离线")
        self.counters["WRITE"] += 1
        self.transactions.append(("WRITE", variable.key))
        fault = self.write_faults.pop(self.counters["WRITE"], None)
        if fault == "reject":
            raise ValueError("模拟设备拒绝写入")
        if fault == "mismatch":
            await self.read(variable, endian)
            raise ValueError("设备读回值与确认值不同")
        self.values[variable.key] = variable.decode(data, endian)
        if fault == "ack_lost":
            raise TimeoutError("模拟设备已写入，但 ACK 丢失")
        if fault == "disconnect":
            self.close()
            raise ConnectionError("模拟设备已写入，但连接断开")
        await asyncio.sleep(0)
        seen = await self.read(variable, endian)
        if seen != data:
            raise ValueError("设备读回值与确认值不同")
        return variable.decode(seen, endian)

    async def image_control(self, enabled):
        self.image_enabled = enabled

    async def persist(self, variable, data):
        if not self.online or variable.encode(self.values[variable.key], self.endian) != data:
            raise ValueError("保存前车辆的值已变化")
        self.flash_values[variable.key] = self.values[variable.key]
        self.flash_data[variable.address] = data
        self.counters["PERSIST"] += 1

    async def boot_entries(self):
        return self.flash_data.copy()

    async def remove_parameter(self, variable, expected, build):
        if not self.online or self.build_id != build or self.flash_data.get(variable.address) != expected:
            raise ValueError("Flash 条目已变化")
        self.counters["REMOVE"] += 1
        del self.flash_data[variable.address]
        self.flash_values.pop(variable.key, None)

    def image(self):
        if not self.image_enabled:
            return None
        micros = (self.clock_ns() - self.base_ns) // 1000
        number = micros // 66667
        if number == self.image_frame:
            return None
        self.image_frame = number
        return mock_image(micros, number)

    def close(self):
        self.online = False
        self.current.clear()
        self.next_due.clear()
        self.delayed_sample = None
        self.image_enabled = False
