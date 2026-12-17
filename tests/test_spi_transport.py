"""SPI 回退主机原型的离线回归测试（unittest，不接真实 SPI 硬件）。

运行（仓库根目录，Python 3.11+）：

    python -m unittest tests.test_spi_transport -v
    # 或
    python tests/test_spi_transport.py -v

测试里的 fake 从机/后端独立实现槽布局与 CRC 参考算法，不复用生产
``encode_slot``/``decode_slot``，以发现主机实现与线格式的偏差。
spidev 通过注入 fake 模块验证配置与调用，不访问 /dev/spidev*。
"""

from __future__ import annotations

from collections import deque
import struct
import sys
import time
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "gateway") not in sys.path:
    sys.path.insert(0, str(ROOT / "gateway"))

from smartcar_debug import agent_protocol as wire  # noqa: E402
from smartcar_debug import spi_transport as st  # noqa: E402

SLOT = st.SPI_SLOT_SIZE
XFER = st.SPI_XFER_SIZE
ZERO_SLOT = bytes(SLOT)
REQUEST = st.SPI_SLOT_REQUEST
RESPONSE = st.SPI_SLOT_RESPONSE
CONTINUE = st.SPI_SLOT_CONTINUE


# ---------------------------------------------------------------------------
# 测试侧独立参考实现：位运算 CRC、槽编码、v2 逻辑帧
# ---------------------------------------------------------------------------

def crc16_ref(data: bytes) -> int:
    """独立的逐位 CRC-16/CCITT-FALSE 参考实现。"""
    crc = 0xFFFF
    for value in data:
        crc ^= value << 8
        for _ in range(8):
            if crc & 0x8000:
                crc = ((crc << 1) ^ 0x1021) & 0xFFFF
            else:
                crc = (crc << 1) & 0xFFFF
    return crc


def make_slot(
    kind: int,
    sequence: int,
    payload: bytes = b"",
    *,
    more: bool = False,
    magic: bytes = b"SP",
    version: int = 1,
    flags: int | None = None,
    reserved: int = 0,
    length: int | None = None,
    crc: int | None = None,
    padding: bytes | None = None,
) -> bytes:
    """测试侧槽编码器，可构造合法槽，也可构造带合法 CRC 的语义错误槽。"""
    if flags is None:
        flags = 0x01 if more else 0
    if length is None:
        length = len(payload)
    prefix = struct.pack("<2sBBBBHH", magic, version, kind, flags, reserved, sequence, length)
    stored = crc16_ref(prefix + payload) if crc is None else crc
    raw = prefix + struct.pack("<H", stored) + payload
    if padding is None:
        padding = bytes(SLOT - len(raw))
    return raw + padding


def v2_frame(command: int, sequence: int, payload: bytes = b"", *, version: int = 2) -> bytes:
    return struct.pack("<BBHH", version, command, sequence, len(payload)) + payload


def parse_v2(raw: bytes) -> dict:
    version, command, sequence, length = struct.unpack_from("<BBHH", raw, 0)
    assert version == 2, version
    assert len(raw) == wire.HEADER_SIZE + length, (len(raw), length)
    return {
        "version": version,
        "command": command,
        "sequence": sequence,
        "payload": raw[wire.HEADER_SIZE:],
    }


def ack_frame(req: dict, status: int = 0) -> bytes:
    return v2_frame(wire.CMD_ACK, req["seq"], bytes([req["command"], status]))


def counters(**values: int) -> dict[str, int]:
    result = {name: 0 for name in st.COUNTER_NAMES}
    result.update(values)
    return result


def is_response_phase(tx: bytes) -> bool:
    """split 的响应相位是 512B 全零；single 的单次 1024B xfer 承载响应。"""
    return len(tx) == XFER or (len(tx) == SLOT and tx == ZERO_SLOT)


def is_request_phase(tx: bytes) -> bool:
    """split 的请求相位是 512B 非零槽；single 的单次 1024B xfer 承载请求。"""
    return len(tx) == XFER or (len(tx) == SLOT and tx != ZERO_SLOT)


def response_offset(tx: bytes) -> int:
    return SLOT if len(tx) == XFER else 0


def rewrite_response_slot(rx: bytes, tx: bytes, **changes: object) -> bytes:
    """改写 RX 中的响应槽并用测试侧 CRC 重算，使语义错误不混入 CRC 错误。"""
    offset = response_offset(tx)
    raw = rx[offset:offset + SLOT]
    magic, version, kind, flags, reserved, seq, length = struct.unpack_from("<2sBBBBHH", raw, 0)
    old_payload = raw[st.SPI_SLOT_HEADER_SIZE:st.SPI_SLOT_HEADER_SIZE + length]
    payload = changes.get("payload", old_payload)
    slot = make_slot(
        changes.get("kind", kind),  # type: ignore[arg-type]
        changes.get("seq", seq),  # type: ignore[arg-type]
        payload,  # type: ignore[arg-type]
        magic=changes.get("magic", magic),  # type: ignore[arg-type]
        version=changes.get("version", version),  # type: ignore[arg-type]
        flags=changes.get("flags", flags),  # type: ignore[arg-type]
        reserved=changes.get("reserved", reserved),  # type: ignore[arg-type]
        length=changes.get("length", len(payload)),  # type: ignore[arg-type]
        crc=changes.get("crc"),  # type: ignore[arg-type]
    )
    return rx[:offset] + slot + rx[offset + SLOT:]


# ---------------------------------------------------------------------------
# 测试替身：fake 从机、fake 后端、fake spidev
# ---------------------------------------------------------------------------

class FakeSpiSlave:
    """按线格式独立解析主机槽/请求并生成响应槽的 fake 从机。

    * split 模式：请求相位返回 RX 回显（主机应忽略），同时把响应挂起；下一条
      512B 全零事务返回挂起的响应槽。
    * single 模式：一次 1024B 事务 = 请求槽 + 响应槽。
    * ``chunk_size`` 用于把一条 v2 应答帧拆成多个 RESPONSE 槽（MORE 标志），
      主机须用 CONTINUE 槽逐片取回。
    """

    def __init__(self, reply, *, chunk_size: int | None = None) -> None:
        self.reply = reply
        self.chunk_size = chunk_size
        self.requests: list[dict] = []
        self.continuations: list[int] = []
        self.pending_response: bytes | None = None
        self.queue: deque[bytes] = deque()

    @staticmethod
    def parse_host_slot(slot: bytes) -> tuple[int, int, int, bytes]:
        assert len(slot) == SLOT, len(slot)
        magic, version, kind, flags, reserved, seq, length = struct.unpack_from("<2sBBBBHH", slot, 0)
        assert magic == b"SP", magic
        assert version == 1, version
        assert reserved == 0, reserved
        assert length <= st.SPI_SLOT_PAYLOAD_MAX, length
        payload = slot[st.SPI_SLOT_HEADER_SIZE:st.SPI_SLOT_HEADER_SIZE + length]
        assert crc16_ref(slot[:10] + payload) == struct.unpack_from("<H", slot, 10)[0], "主机请求槽 CRC 错"
        assert slot[st.SPI_SLOT_HEADER_SIZE + length:] == bytes(SLOT - st.SPI_SLOT_HEADER_SIZE - length), "主机请求槽 padding 必须为零"
        return kind, flags, seq, payload

    def _chunks(self, raw: bytes) -> list[bytes]:
        if self.chunk_size is None:
            return [raw]
        chunks = [raw[i:i + self.chunk_size] for i in range(0, len(raw), self.chunk_size)]
        return chunks or [b""]

    def _handle_slot(self, slot: bytes) -> bytes:
        kind, flags, seq, payload = self.parse_host_slot(slot)
        assert flags == 0, flags
        if kind == REQUEST:
            self.queue.clear()  # 新 REQUEST 隐含丢弃旧分片，等价于从机复位本事务状态
            v2 = parse_v2(payload)
            assert v2["sequence"] == seq, (v2["sequence"], seq)
            req = dict(v2, seq=seq, slot_sequence=seq, raw=payload)
            self.requests.append(req)
            raw = self.reply(req)
            chunks = self._chunks(raw)
            slots = [
                make_slot(RESPONSE, seq, chunk, more=(index < len(chunks) - 1))
                for index, chunk in enumerate(chunks)
            ]
            self.queue = deque(slots[1:])
            return slots[0]
        if kind == CONTINUE:
            assert payload == b"", payload
            assert self.queue, "CONTINUE 到达时从机没有待发分片"
            self.continuations.append(seq)
            return self.queue.popleft()
        raise AssertionError(f"从机不应收到槽类型 {kind}")

    def on_xfer(self, tx: bytes, index: int) -> bytes:
        if len(tx) == XFER:
            request_slot, padding = tx[:SLOT], tx[SLOT:]
            assert padding == ZERO_SLOT, "single 事务后半必须是全零占位"
            return request_slot + self._handle_slot(request_slot)
        assert len(tx) == SLOT, len(tx)
        if tx == ZERO_SLOT:
            assert self.pending_response is not None, "响应相位到达时从机尚未准备响应"
            response, self.pending_response = self.pending_response, None
            return response
        response = self._handle_slot(tx)
        self.pending_response = response
        return tx  # 请求相位 RX 是回显，主机应忽略


class FakeBackend(st.SpiBackend):
    """可注入的 fake SPI 后端：每次 xfer 就是一条 CS 相位，记录原始 TX。"""

    def __init__(self, handler) -> None:
        self.handler = handler
        self.opened = 0
        self.closed = 0
        self.is_open = False
        self.slave_ready = True
        self.configs: list[st.SpiConfig] = []
        self.calls: list[bytes] = []

    def open(self, config: st.SpiConfig) -> None:
        self.opened += 1
        self.configs.append(config)
        self.is_open = True

    def close(self) -> None:
        self.closed += 1
        self.is_open = False

    def ready(self) -> bool:
        return self.is_open and self.slave_ready

    def xfer(self, tx: bytes) -> bytes:
        if not self.is_open:
            raise OSError("fake SPI 后端未打开")
        self.calls.append(bytes(tx))
        return self.handler(bytes(tx), len(self.calls) - 1)


def make_transport(handler, *, mode: str = "split", gap: float = 0.0, **overrides):
    """构造一个 fake 后端传输；gap 用注入的 sleep 记录，避免真实等待。"""
    options = dict(
        speed_hz=1_000_000,
        mode=0,
        timeout_s=0.5,
        retries=2,
        turnaround_mode=mode,
        turnaround_gap_s=gap,
    )
    options.update(overrides)
    config = st.SpiConfig(**options)
    backend = FakeBackend(handler)
    sleeps: list[float] = []
    transport = st.SpiTransport(config, backend, sleep=sleeps.append)
    return transport, backend, sleeps, config


def basic_reply(req: dict) -> bytes:
    command = req["command"]
    if command in (wire.CMD_PING, wire.CMD_WRITE):
        return ack_frame(req)
    if command == wire.CMD_READ:
        return v2_frame(wire.CMD_READ_VALUE, req["seq"], b"\x78\x56\x34\x12")
    raise AssertionError(f"fake slave 未实现命令 {command}")


def crc_fault_handler(slave: FakeSpiSlave, *, response_number: int = 1):
    """让第 N 个响应相位带坏 CRC（仅一次），其余正常。"""
    state = {"responses": 0, "done": False}

    def handler(tx: bytes, index: int) -> bytes:
        rx = slave.on_xfer(tx, index)
        if is_response_phase(tx):
            state["responses"] += 1
            if state["responses"] == response_number and not state["done"]:
                state["done"] = True
                offset = response_offset(tx)
                body = bytearray(rx)
                body[offset + 10] ^= 0xFF  # 翻转 CRC 字段，不改变其它语义
                rx = bytes(body)
        return rx

    return handler


class FakeSpiDev:
    """最小 spidev.SpiDev 替身：记录 open/close/配置属性与 xfer2 数据。"""

    _CONFIG_ATTRS = ("max_speed_hz", "mode", "bits_per_word", "lsbfirst")

    def __init__(self, *, handler=None, fail_open: bool = False, fail_attr: str | None = None) -> None:
        object.__setattr__(self, "handler", handler)
        object.__setattr__(self, "fail_open", fail_open)
        object.__setattr__(self, "fail_attr", fail_attr)
        object.__setattr__(self, "opened", None)
        object.__setattr__(self, "closed", 0)
        object.__setattr__(self, "tx_log", [])

    def __setattr__(self, name: str, value: object) -> None:
        if name in self._CONFIG_ATTRS and getattr(self, "fail_attr", None) == name:
            raise OSError(f"fake spidev 拒绝设置 {name}")
        object.__setattr__(self, name, value)

    def open(self, bus: int, device: int) -> None:
        if self.fail_open:
            raise OSError("No such file or directory")
        self.opened = (bus, device)

    def xfer2(self, data) -> list[int]:
        tx = bytes(data)
        self.tx_log.append(tx)
        if self.handler is not None:
            return list(self.handler(tx, len(self.tx_log) - 1))
        return [0] * len(tx)

    def close(self) -> None:
        self.closed += 1


# ---------------------------------------------------------------------------
# CRC 与槽格式
# ---------------------------------------------------------------------------

class CrcAndSlotTests(unittest.TestCase):
    def test_crc16_ccitt_false_known_vectors_and_reference(self):
        self.assertEqual(st.crc16_ccitt_false(b"123456789"), 0x29B1)
        self.assertEqual(st.crc16_ccitt_false(b""), 0xFFFF)
        self.assertEqual(crc16_ref(b"123456789"), 0x29B1)
        for sample in (b"\x00", b"\xff", bytes(range(64)), b"SmartCar-E18 SPI fallback"):
            self.assertEqual(st.crc16_ccitt_false(sample), crc16_ref(sample))

    def test_slot_layout_matches_wire_spec(self):
        payload = b"\x02\x0f\x00\x07\x00\x00"  # 任意 v2 帧字节序列
        slot = st.encode_slot(RESPONSE, 0x1234, payload, more=True)
        self.assertEqual(len(slot), SLOT)
        self.assertEqual(slot[0:2], b"SP")
        self.assertEqual(slot[2], 1)
        self.assertEqual(slot[3], RESPONSE)
        self.assertEqual(slot[4], 0x01)
        self.assertEqual(slot[5], 0)
        self.assertEqual(struct.unpack_from("<H", slot, 6)[0], 0x1234)
        self.assertEqual(struct.unpack_from("<H", slot, 8)[0], len(payload))
        self.assertEqual(struct.unpack_from("<H", slot, 10)[0], crc16_ref(slot[:10] + payload))
        self.assertEqual(slot[12:12 + len(payload)], payload)
        self.assertEqual(slot[12 + len(payload):], bytes(SLOT - 12 - len(payload)))

    def test_encode_decode_slot_roundtrip_and_padding_is_ignored(self):
        for kind, payload, more in (
            (REQUEST, b"request-payload", False),
            (RESPONSE, b"response-payload", True),
            (CONTINUE, b"", False),
        ):
            with self.subTest(kind=kind):
                encoded = st.encode_slot(kind, 99, payload, more=more)
                decoded = st.decode_slot(encoded, expected_kind=kind, expected_sequence=99)
                self.assertEqual(decoded, st.SpiSlot(kind=kind, sequence=99, payload=payload, more=more))
                # 发送方零填充；接收方忽略 padding（padding 不在 CRC 覆盖范围内）
                dirty = bytearray(encoded)
                dirty[12 + len(payload):] = b"\xA5" * (SLOT - 12 - len(payload))
                self.assertEqual(st.decode_slot(bytes(dirty), expected_kind=kind).payload, payload)

    def test_decode_slot_rejects_semantic_and_crc_corruption(self):
        good = st.encode_slot(RESPONSE, 10, b"payload")
        self.assertEqual(st.decode_slot(good).payload, b"payload")
        cases = [
            ("short", good[:SLOT - 1], st.SpiFramingError, "short", "short_xfers"),
            ("magic", make_slot(RESPONSE, 10, b"x", magic=b"XP"), st.SpiFramingError, "magic", "bad_frames"),
            ("version", make_slot(RESPONSE, 10, b"x", version=2), st.SpiFramingError, "version", "bad_frames"),
            ("type", make_slot(REQUEST, 10, b"x"), st.SpiFramingError, "type", "bad_frames"),
            ("flags", make_slot(RESPONSE, 10, b"x", flags=0x02), st.SpiFramingError, "flags", "bad_frames"),
            ("reserved", make_slot(RESPONSE, 10, b"x", reserved=1), st.SpiFramingError, "reserved", "bad_frames"),
            ("length", make_slot(RESPONSE, 10, b"", length=501), st.SpiFramingError, "length", "bad_frames"),
            ("crc", make_slot(RESPONSE, 10, b"x", crc=0x0000), st.SpiFramingError, "crc", "crc_errors"),
        ]
        for name, slot, error_type, kind, counter in cases:
            with self.subTest(case=name):
                with self.assertRaises(error_type) as ctx:
                    st.decode_slot(slot, expected_kind=RESPONSE, expected_sequence=10)
                self.assertEqual(ctx.exception.kind, kind)
                self.assertEqual(ctx.exception.counter, counter)
        with self.subTest(case="more_on_request"):
            with self.assertRaises(st.SpiFramingError) as ctx:
                st.decode_slot(make_slot(REQUEST, 10, b"", flags=0x01), expected_kind=REQUEST)
            self.assertEqual(ctx.exception.kind, "flags")
        with self.subTest(case="sequence"):
            with self.assertRaises(st.SpiSequenceError):
                st.decode_slot(make_slot(RESPONSE, 11, b"x"), expected_kind=RESPONSE, expected_sequence=10)

    def test_encode_slot_argument_checks(self):
        for args, kwargs in (
            ((99, 1, b""), {}),
            ((RESPONSE, -1, b""), {}),
            ((RESPONSE, 0x10000, b""), {}),
            ((RESPONSE, 1, b"x" * 501), {}),
            ((REQUEST, 1, b""), {"more": True}),
            ((CONTINUE, 1, b""), {"more": True}),
        ):
            with self.subTest(args=args, kwargs=kwargs):
                with self.assertRaises(st.SpiProtocolError):
                    st.encode_slot(*args, **kwargs)


# ---------------------------------------------------------------------------
# 配置与能力降级常量
# ---------------------------------------------------------------------------

class ConfigAndProfileTests(unittest.TestCase):
    def test_config_defaults_and_linux_device_path(self):
        cfg = st.SpiConfig()
        self.assertEqual(cfg.device_path, "/dev/spidev0.0")
        self.assertEqual(cfg.chip_select, 0)
        self.assertEqual(cfg.bits_per_word, 8)
        self.assertEqual(cfg.mode, 0)
        self.assertEqual(cfg.turnaround_mode, "split")
        self.assertEqual(cfg.turnaround_gap_s, 0.001)
        self.assertEqual(cfg.turnaround_gap, 0.001)
        self.assertEqual(cfg.timeout_s, st.SPI_PROFILE_LOW.timeout_s)
        self.assertEqual(cfg.speed_hz, st.SPI_PROFILE_LOW.speed_hz)
        self.assertEqual(cfg.retries, st.SPI_PROFILE_LOW.retries)
        other = st.SpiConfig(bus=3, device=1, speed_hz=4_000_000, mode=3)
        self.assertEqual(other.device_path, "/dev/spidev3.1")
        self.assertEqual(other.chip_select, 1)
        self.assertEqual(other.turnaround_mode, "split")

    def test_config_rejects_invalid_values(self):
        bad = [
            dict(mode=4),
            dict(mode=-1),
            dict(bits_per_word=16),
            dict(bus=-1),
            dict(bus=256),
            dict(device=-1),
            dict(device=256),
            dict(speed_hz=0),
            dict(speed_hz=-1),
            dict(timeout_s=0),
            dict(timeout_s=float("nan")),
            dict(timeout_s=float("inf")),
            dict(retries=-1),
            dict(retries=11),
            dict(retries=True),
            dict(turnaround_mode="poll"),
            dict(turnaround_gap_s=-0.1),
            dict(turnaround_gap_s=2.0),
            dict(turnaround_gap_s=float("inf")),
        ]
        for kwargs in bad:
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(ValueError):
                    st.SpiConfig(**kwargs)

    def test_profiles_degrade_common_capabilities(self):
        low, medium = st.SPI_PROFILE_LOW, st.SPI_PROFILE_MEDIUM
        self.assertEqual(st.SPI_PROFILES, {"low": low, "medium": medium})
        for profile in (low, medium):
            for kept in ("read_values", "short_recording", "write_requires_ack"):
                self.assertTrue(profile.allows(kept), (profile.name, kept))
            for disabled in st.SPI_DISABLED_FEATURES:
                self.assertFalse(profile.allows(disabled), (profile.name, disabled))
                self.assertFalse(getattr(profile, disabled), (profile.name, disabled))
            self.assertTrue(profile.read_values)
            self.assertTrue(profile.short_recording)
            self.assertTrue(profile.write_requires_ack)
            self.assertFalse(profile.image)
            self.assertFalse(profile.high_rate_vofa)
            self.assertFalse(profile.long_recording)
            self.assertFalse(profile.log_stream)
            self.assertFalse(profile.log_flood)
        self.assertEqual(st.SPI_DISABLED_FEATURES, ("image", "high_rate_vofa", "long_recording", "log_stream", "log_flood"))
        # 中档仅在速率/容量/短录时长上放宽，不放开任何被降级能力
        self.assertLess(low.speed_hz, medium.speed_hz)
        self.assertGreater(low.timeout_s, medium.timeout_s, "低档更慢，给予更宽的超时")
        self.assertLess(low.max_slots, medium.max_slots)
        self.assertLess(low.max_groups, medium.max_groups)
        self.assertGreater(low.min_period_ms, medium.min_period_ms)
        self.assertLess(low.short_record_seconds, medium.short_record_seconds)
        self.assertGreater(low.short_record_seconds, 0)
        with self.assertRaises(ValueError):
            low.allows("link_caps")
        with self.assertRaises(ValueError):
            low.allows("")

    def test_config_for_profile_uses_profile_limits(self):
        for profile in (st.SPI_PROFILE_LOW, st.SPI_PROFILE_MEDIUM):
            with self.subTest(profile=profile.name):
                cfg = st.config_for_profile(profile, bus=1, device=1, mode=3)
                self.assertEqual((cfg.bus, cfg.device, cfg.mode), (1, 1, 3))
                self.assertEqual(cfg.device_path, "/dev/spidev1.1")
                self.assertEqual(cfg.speed_hz, profile.speed_hz)
                self.assertEqual(cfg.timeout_s, profile.timeout_s)
                self.assertEqual(cfg.retries, profile.retries)
                self.assertEqual(cfg.turnaround_mode, "split")
                self.assertEqual(cfg.turnaround_gap_s, 0.001)


# ---------------------------------------------------------------------------
# SpidevBackend（不接真实硬件：fake spidev 模块 / 缺失 spidev）
# ---------------------------------------------------------------------------

class SpidevBackendTests(unittest.TestCase):
    def test_spidev_missing_reports_actionable_error(self):
        with mock.patch.dict(sys.modules, {"spidev": None}):
            backend = st.SpidevBackend()
            self.assertFalse(backend.ready())
            with self.assertRaises(st.SpiBackendError) as ctx:
                backend.open(st.SpiConfig())
            self.assertIn("spidev", str(ctx.exception))
            self.assertFalse(backend.ready())
            with self.assertRaises(st.SpiBackendError):
                backend.xfer(bytes(SLOT))

    def test_spidev_backend_configures_linux_device_and_xfers(self):
        dev = FakeSpiDev()
        module = types.SimpleNamespace(SpiDev=lambda: dev)
        config = st.SpiConfig(bus=1, device=1, speed_hz=4_000_000, mode=3, bits_per_word=8)
        with mock.patch.dict(sys.modules, {"spidev": module}):
            backend = st.SpidevBackend()
            backend.open(config)
            self.assertEqual(dev.opened, (1, 1))
            self.assertEqual(dev.max_speed_hz, 4_000_000)
            self.assertEqual(dev.mode, 3)
            self.assertEqual(dev.bits_per_word, 8)
            self.assertIs(dev.lsbfirst, False)
            self.assertTrue(backend.ready())
            # split 相位：512B；single 事务：1024B
            self.assertEqual(backend.xfer(bytes(range(256)) * 2), bytes(512))
            self.assertEqual(backend.xfer(bytes(range(256)) * 4), bytes(1024))
            self.assertEqual([len(tx) for tx in dev.tx_log], [512, 1024])
            self.assertEqual(dev.tx_log[0], bytes(range(256)) * 2)
            with self.assertRaises(st.SpiIoError):
                backend.xfer(bytes(100))
            with self.assertRaises(st.SpiBackendError):
                backend.open(config)  # 重复打开拒绝
            backend.close()
            backend.close()  # 幂等
            self.assertEqual(dev.closed, 1)
            self.assertFalse(backend.ready())
            with self.assertRaises(st.SpiBackendError):
                backend.xfer(bytes(SLOT))

    def test_spidev_open_failure_closes_device_and_wraps_error(self):
        cases = [dict(fail_open=True), dict(fail_attr="mode"), dict(fail_attr="max_speed_hz"), dict(fail_attr="bits_per_word")]
        for flags in cases:
            with self.subTest(flags=flags):
                dev = FakeSpiDev(**flags)
                module = types.SimpleNamespace(SpiDev=lambda: dev)
                config = st.SpiConfig(bus=0, device=1, mode=1)
                with mock.patch.dict(sys.modules, {"spidev": module}):
                    backend = st.SpidevBackend()
                    with self.assertRaises(st.SpiBackendError) as ctx:
                        backend.open(config)
                    self.assertIn("/dev/spidev0.1", str(ctx.exception))
                    self.assertGreaterEqual(dev.closed, 1, "打开失败必须关闭已打开的 spidev 句柄")
                    self.assertFalse(backend.ready())

    def test_transport_over_spidev_backend_with_fake_spidev_module(self):
        for mode in ("split", "single"):
            with self.subTest(mode=mode):
                slave = FakeSpiSlave(basic_reply)
                dev = FakeSpiDev(handler=slave.on_xfer)
                module = types.SimpleNamespace(SpiDev=lambda: dev)
                config = st.SpiConfig(bus=1, device=1, speed_hz=4_000_000, timeout_s=0.5, turnaround_mode=mode)
                with mock.patch.dict(sys.modules, {"spidev": module}):
                    transport = st.SpiTransport(config, sleep=lambda seconds: None)
                    transport.open()
                    self.assertTrue(transport.ping())
                    self.assertTrue(transport.ready())
                    transport.close()
                self.assertEqual(dev.opened, (1, 1))
                self.assertEqual(dev.max_speed_hz, 4_000_000)
                self.assertIs(dev.lsbfirst, False)
                self.assertEqual(dev.closed if hasattr(dev, "closed") else 0, 1)
                expected = [SLOT, SLOT] if mode == "split" else [XFER]
                self.assertEqual([len(tx) for tx in dev.tx_log], expected)
                if mode == "split":
                    self.assertEqual(dev.tx_log[1], ZERO_SLOT)
                else:
                    self.assertEqual(dev.tx_log[0][SLOT:], ZERO_SLOT)


# ---------------------------------------------------------------------------
# 生命周期 / ready / state
# ---------------------------------------------------------------------------

class LifecycleTests(unittest.TestCase):
    def test_open_close_ready_state_and_counter_snapshot(self):
        slave = FakeSpiSlave(basic_reply)
        transport, backend, sleeps, config = make_transport(slave.on_xfer)
        self.assertFalse(transport.ready())
        before = transport.state()
        self.assertFalse(before.opened)
        self.assertFalse(before.ready)
        self.assertFalse(before.faulted)
        self.assertFalse(before.backend_ready)
        self.assertIsNone(before.last_error)
        self.assertEqual(before.counters, counters())
        with self.assertRaises(st.SpiNotReadyError):
            transport.xfer(wire.CMD_PING)
        self.assertEqual(backend.calls, [])

        self.assertIs(transport.open(), transport)
        self.assertTrue(transport.ready())
        opened = transport.state()
        self.assertTrue(opened.opened)
        self.assertTrue(opened.ready)
        self.assertTrue(opened.backend_ready)
        self.assertIs(opened.config, config)
        self.assertEqual(opened.counters, counters())
        opened.counters["requests"] = 999
        self.assertEqual(transport.state().counters["requests"], 0, "state() 必须返回计数器副本")

        with self.assertRaises(st.SpiError):
            transport.open()  # 重复打开拒绝
        self.assertEqual(backend.opened, 1)

        self.assertTrue(transport.ping())
        self.assertEqual(transport.state().counters, counters(requests=1, attempts=1, transactions=1, xfers=2, ok=1))
        self.assertEqual(len(backend.calls), 2)

        transport.close()
        transport.close()  # 幂等
        self.assertEqual(backend.closed, 1)
        self.assertFalse(transport.ready())
        closed = transport.state()
        self.assertFalse(closed.opened)
        self.assertFalse(closed.ready)
        self.assertFalse(closed.faulted)
        self.assertEqual(closed.counters["ok"], 1)
        with self.assertRaises(st.SpiNotReadyError):
            transport.xfer(wire.CMD_PING)
        self.assertEqual(len(backend.calls), 2, "关闭后不得再触碰后端")

        transport.open()  # 新会话：计数器、序号、故障清零
        self.assertEqual(transport.state().counters, counters())
        self.assertTrue(transport.ping())
        self.assertEqual(struct.unpack_from("<H", backend.calls[-2], 6)[0], 1, "重新打开后序号从 1 开始")
        self.assertEqual(slave.requests[-1]["seq"], 1)

    def test_backend_not_ready_blocks_transactions(self):
        slave = FakeSpiSlave(basic_reply)
        transport, backend, _, _ = make_transport(slave.on_xfer)
        transport.open()
        backend.slave_ready = False
        self.assertFalse(transport.ready())
        state = transport.state()
        self.assertFalse(state.ready)
        self.assertFalse(state.backend_ready)
        with self.assertRaises(st.SpiNotReadyError):
            transport.ping()
        self.assertEqual(backend.calls, [])
        self.assertEqual(slave.requests, [])
        self.assertEqual(transport.state().counters, counters())
        backend.slave_ready = True
        self.assertTrue(transport.ready())
        self.assertTrue(transport.ping())
        self.assertEqual(transport.state().counters, counters(requests=1, attempts=1, transactions=1, xfers=2, ok=1))

    def test_transport_argument_types(self):
        with self.assertRaises(TypeError):
            st.SpiTransport("not-a-config", FakeBackend(lambda tx, i: tx))
        with self.assertRaises(TypeError):
            st.SpiTransport(st.SpiConfig(), object())
        with self.assertRaises(TypeError):
            st.SpiTransport(st.SpiConfig(), FakeBackend(lambda tx, i: tx), sleep=42)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# 命令语义：PING / READ / WRITE / ACK
# ---------------------------------------------------------------------------

class CommandTests(unittest.TestCase):
    def test_ping_slots_and_agent_v2_reuse_in_both_modes(self):
        for mode in ("split", "single"):
            with self.subTest(mode=mode):
                slave = FakeSpiSlave(basic_reply)
                transport, backend, sleeps, _ = make_transport(
                    slave.on_xfer, mode=mode, gap=0.001, timeout_s=0.5
                )
                transport.open()
                self.assertTrue(transport.ping())

                if mode == "split":
                    self.assertEqual([len(call) for call in backend.calls], [SLOT, SLOT])
                    self.assertEqual(backend.calls[1], ZERO_SLOT, "split 响应 CS 只送全零占位")
                    self.assertEqual(sleeps, [0.001], "split 两条 CS 之间等待 turnaround_gap_s")
                    request_slot = backend.calls[0]
                else:
                    self.assertEqual([len(call) for call in backend.calls], [XFER])
                    self.assertEqual(sleeps, [], "single 模式不使用 turnaround gap")
                    self.assertEqual(backend.calls[0][SLOT:], ZERO_SLOT)
                    request_slot = backend.calls[0][:SLOT]

                # 请求槽：固定 512B，SP/版本/REQUEST/seq/len/CRC，尾部零填充
                self.assertEqual(request_slot[:2], b"SP")
                self.assertEqual(request_slot[2], 1)
                self.assertEqual(request_slot[3], REQUEST)
                self.assertEqual(request_slot[4:6], b"\x00\x00")
                seq = struct.unpack_from("<H", request_slot, 6)[0]
                self.assertEqual(seq, 1)
                length = struct.unpack_from("<H", request_slot, 8)[0]
                payload = request_slot[12:12 + length]
                self.assertEqual(crc16_ref(request_slot[:10] + payload), struct.unpack_from("<H", request_slot, 10)[0])
                self.assertEqual(request_slot[12 + length:], bytes(SLOT - 12 - length))

                # 负载 = 去 COBS 的 agent-v2 逻辑帧，可直接交给现有 wire.parse_frame
                self.assertEqual(payload, wire.cobs_decode(wire.build_frame(wire.CMD_PING, 1)[:-1]))
                self.assertNotEqual(payload, wire.build_frame(wire.CMD_PING, 1))
                self.assertEqual(payload, b"\x02" + bytes([wire.CMD_PING]) + struct.pack("<H", 1) + b"\x00\x00")
                frame = wire.parse_frame(payload)
                self.assertEqual(frame, wire.Frame(version=2, command=wire.CMD_PING, sequence=1, payload=b""))

                # 从机收到一个合法 v2 PING，并回 ACK <PING, OK>；主机不解析 RX 前半
                self.assertEqual(len(slave.requests), 1)
                self.assertEqual(slave.requests[0]["command"], wire.CMD_PING)
                self.assertEqual(slave.requests[0]["payload"], b"")
                self.assertEqual(transport.state().counters, counters(
                    requests=1, attempts=1, transactions=1,
                    xfers=2 if mode == "split" else 1, ok=1,
                ))
                self.assertIsNone(transport.state().last_error)

    def test_xfer_returns_matching_ack_payload(self):
        slave = FakeSpiSlave(basic_reply)
        transport, _, _, _ = make_transport(slave.on_xfer)
        transport.open()
        self.assertEqual(transport.xfer(wire.CMD_PING), bytes([wire.CMD_PING, wire.STATUS_OK]))
        self.assertEqual(transport.state().counters["ok"], 1)

    def test_read_value_roundtrip_sequences_increment(self):
        slave = FakeSpiSlave(basic_reply)
        for mode in ("split", "single"):
            with self.subTest(mode=mode):
                slave = FakeSpiSlave(basic_reply)
                transport, backend, _, _ = make_transport(slave.on_xfer, mode=mode)
                transport.open()
                self.assertEqual(transport.read_value(0x20001234, 4), b"\x78\x56\x34\x12")
                self.assertEqual(transport.read_value(0x20001238, 4), b"\x78\x56\x34\x12")
                self.assertEqual([r["command"] for r in slave.requests], [wire.CMD_READ, wire.CMD_READ])
                self.assertEqual(slave.requests[0]["payload"], struct.pack("<IB", 0x20001234, 4))
                self.assertEqual(slave.requests[1]["payload"], struct.pack("<IB", 0x20001238, 4))
                self.assertEqual([r["seq"] for r in slave.requests], [1, 2], "每次请求递增序号")
                self.assertEqual(transport.state().counters, counters(
                    requests=2, attempts=2, transactions=2,
                    xfers=4 if mode == "split" else 2, ok=2,
                ))

    def test_read_value_protocol_and_argument_checks(self):
        slave = FakeSpiSlave(lambda req: v2_frame(wire.CMD_READ_VALUE, req["seq"], b"\x01\x02"))
        transport, backend, _, _ = make_transport(slave.on_xfer)
        transport.open()
        with self.assertRaises(st.SpiProtocolError) as ctx:
            transport.read_value(0x20000000, 4)
        self.assertIn("期望 4 字节", str(ctx.exception))
        self.assertEqual(transport.state().counters, counters(
            requests=1, attempts=1, transactions=1, xfers=2, protocol_errors=1, failed=1,
        ))
        self.assertEqual(transport.state().last_error is not None, True)
        self.assertEqual(len(slave.requests), 1, "语义错误不得重试")
        self.assertTrue(transport.ready(), "协议错误不置故障")
        before = len(backend.calls)
        for address, width in ((0, 4), (0x1_0000_0000, 4), (0x20000000, 3), (0x20000000, 8), (-1, 4)):
            with self.subTest(address=address, width=width):
                with self.assertRaises(st.SpiProtocolError):
                    transport.read_value(address, width)
        self.assertEqual(len(backend.calls), before, "非法参数不得发起 SPI 事务")
        self.assertEqual(transport.state().counters["requests"], 1)

    def test_write_value_requires_ack_then_reads_back(self):
        for mode in ("split", "single"):
            with self.subTest(mode=mode):
                memory = {"value": b"\x00\x00\x00\x00"}

                def reply(req: dict) -> bytes:
                    if req["command"] == wire.CMD_WRITE:
                        address, width = struct.unpack_from("<IB", req["payload"], 0)
                        self.assertEqual(address, 0x20000010)
                        memory["value"] = req["payload"][5:5 + width]
                        return ack_frame(req)
                    if req["command"] == wire.CMD_READ:
                        return v2_frame(wire.CMD_READ_VALUE, req["seq"], memory["value"])
                    raise AssertionError(req)

                slave = FakeSpiSlave(reply)
                transport, backend, _, _ = make_transport(slave.on_xfer, mode=mode)
                transport.open()
                new_value = b"\x01\x02\x03\x04"
                self.assertEqual(transport.write_value(0x20000010, new_value), new_value)
                self.assertEqual([r["command"] for r in slave.requests], [wire.CMD_WRITE, wire.CMD_READ])
                self.assertEqual(slave.requests[0]["payload"], struct.pack("<IB", 0x20000010, 4) + new_value)
                self.assertEqual(slave.requests[1]["payload"], struct.pack("<IB", 0x20000010, 4))
                self.assertEqual([r["seq"] for r in slave.requests], [1, 2])
                self.assertEqual(transport.state().counters, counters(
                    requests=2, attempts=2, transactions=2,
                    xfers=4 if mode == "split" else 2, ok=2,
                ))

    def test_write_value_ack_rejection_is_not_retried_and_skips_readback(self):
        slave = FakeSpiSlave(lambda req: ack_frame(req, status=wire.STATUS_ADDRESS_RANGE))
        transport, backend, _, _ = make_transport(slave.on_xfer, retries=2)
        transport.open()
        with self.assertRaises(st.SpiRejected) as ctx:
            transport.write_value(0x20000010, b"\x01\x02\x03\x04")
        self.assertEqual(ctx.exception.command, wire.CMD_WRITE)
        self.assertEqual(ctx.exception.status, wire.STATUS_ADDRESS_RANGE)
        self.assertEqual(ctx.exception.status_name, "ADDRESS_RANGE")
        self.assertEqual([r["command"] for r in slave.requests], [wire.CMD_WRITE], "ACK 拒绝后不得再发 READ")
        self.assertEqual(transport.state().counters, counters(
            requests=1, attempts=1, transactions=1, xfers=2, rejected=1, failed=1,
        ))
        self.assertTrue(transport.ready())

    def test_write_value_readback_mismatch_counts_verify_error(self):
        def reply(req: dict) -> bytes:
            if req["command"] == wire.CMD_WRITE:
                return ack_frame(req)
            if req["command"] == wire.CMD_READ:
                return v2_frame(wire.CMD_READ_VALUE, req["seq"], b"\x00\x00\x00\x09")
            raise AssertionError(req)

        slave = FakeSpiSlave(reply)
        transport, _, _, _ = make_transport(slave.on_xfer)
        transport.open()
        with self.assertRaises(st.SpiVerifyError) as ctx:
            transport.write_value(0x20000010, b"\x01\x02\x03\x04")
        self.assertIn("不一致", str(ctx.exception))
        self.assertEqual([r["command"] for r in slave.requests], [wire.CMD_WRITE, wire.CMD_READ])
        self.assertEqual(transport.state().counters, counters(
            requests=2, attempts=2, transactions=2, xfers=4, ok=2, verify_errors=1,
        ))
        self.assertEqual(transport.state().counters["protocol_errors"], 0)
        self.assertIn("SpiVerifyError", transport.state().last_error or "")

    def test_write_requires_ack_not_any_response(self):
        cases = [
            ("no_ack_generic_response", lambda req: v2_frame(wire.CMD_READ_VALUE, req["seq"], b"\x00" * 4)),
            ("ack_wrong_echo", lambda req: v2_frame(wire.CMD_ACK, req["seq"], bytes([wire.CMD_READ, 0]))),
            ("ack_short_payload", lambda req: v2_frame(wire.CMD_ACK, req["seq"], b"\x00")),
            ("ack_long_payload", lambda req: v2_frame(wire.CMD_ACK, req["seq"], bytes([wire.CMD_WRITE, 0, 0]))),
        ]
        for name, reply in cases:
            with self.subTest(case=name):
                slave = FakeSpiSlave(reply)
                transport, _, _, _ = make_transport(slave.on_xfer, retries=2)
                transport.open()
                with self.assertRaises(st.SpiProtocolError):
                    transport.write_value(0x20000010, b"\x01\x02\x03\x04")
                self.assertEqual([r["command"] for r in slave.requests], [wire.CMD_WRITE])
                self.assertEqual(transport.state().counters, counters(
                    requests=1, attempts=1, transactions=1, xfers=2, protocol_errors=1, failed=1,
                ))

    def test_read_ack_rejection_is_not_retried(self):
        slave = FakeSpiSlave(lambda req: ack_frame(req, status=wire.STATUS_ADDRESS_RANGE))
        transport, _, _, _ = make_transport(slave.on_xfer)
        transport.open()
        with self.assertRaises(st.SpiRejected) as ctx:
            transport.read_value(0x20000000, 4)
        self.assertEqual(ctx.exception.status, wire.STATUS_ADDRESS_RANGE)
        self.assertEqual(transport.state().counters, counters(
            requests=1, attempts=1, transactions=1, xfers=2, rejected=1, failed=1,
        ))

    def test_generic_xfer_allows_whitelisted_nonzero_ack_status(self):
        slave = FakeSpiSlave(lambda req: ack_frame(req, status=wire.STATUS_VALUE_CHANGED))
        transport, _, _, _ = make_transport(slave.on_xfer)
        transport.open()
        request = struct.pack("<IB", 0x20000000, 1)
        with self.assertRaises(st.SpiRejected) as ctx:
            transport.xfer(wire.CMD_WRITE, request)
        self.assertEqual(ctx.exception.status, wire.STATUS_VALUE_CHANGED)
        self.assertEqual(transport.state().counters, counters(
            requests=1, attempts=1, transactions=1, xfers=2, rejected=1, failed=1,
        ))
        result = transport.xfer(
            wire.CMD_WRITE, request, allowed={wire.STATUS_OK, wire.STATUS_VALUE_CHANGED}
        )
        self.assertEqual(result, bytes([wire.CMD_WRITE, wire.STATUS_VALUE_CHANGED]))
        self.assertEqual(transport.state().counters, counters(
            requests=2, attempts=2, transactions=2, xfers=4, ok=1, rejected=1, failed=1,
        ))

    def test_host_input_validation_does_not_touch_backend(self):
        slave = FakeSpiSlave(basic_reply)
        transport, backend, _, _ = make_transport(slave.on_xfer)
        transport.open()
        cases = [
            ("command_negative", lambda: transport.xfer(-1)),
            ("command_too_large", lambda: transport.xfer(256)),
            ("payload_too_large", lambda: transport.xfer(wire.CMD_WRITE, b"x" * 481)),
            ("payload_wrong_type", lambda: transport.xfer(wire.CMD_WRITE, "text")),
            ("expect_bad", lambda: transport.xfer(wire.CMD_PING, expect=256)),
            ("expect_ack", lambda: transport.xfer(wire.CMD_PING, expect=wire.CMD_ACK)),
            ("allowed_empty", lambda: transport.xfer(wire.CMD_PING, allowed=())),
            ("allowed_bad", lambda: transport.xfer(wire.CMD_PING, allowed=(256,))),
            ("timeout_zero", lambda: transport.xfer(wire.CMD_PING, timeout=0)),
            ("timeout_nan", lambda: transport.xfer(wire.CMD_PING, timeout=float("nan"))),
            ("retries_bad", lambda: transport.xfer(wire.CMD_PING, retries=-1)),
            ("retries_big", lambda: transport.xfer(wire.CMD_PING, retries=11)),
            ("write_len_3", lambda: transport.write_value(0x20000000, b"\x01\x02\x03")),
            ("write_addr_zero", lambda: transport.write_value(0, b"\x01")),
        ]
        for name, action in cases:
            with self.subTest(case=name):
                with self.assertRaises(st.SpiProtocolError):
                    action()
        self.assertEqual(backend.calls, [])
        self.assertEqual(slave.requests, [])
        self.assertEqual(transport.state().counters, counters(), "主机参数错误不计入传输计数器")


# ---------------------------------------------------------------------------
# 重试 / 超时 / 失步 / 故障
# ---------------------------------------------------------------------------

class RetryTimeoutTests(unittest.TestCase):
    def test_crc_error_retries_with_fresh_sequence(self):
        for mode in ("split", "single"):
            with self.subTest(mode=mode):
                slave = FakeSpiSlave(basic_reply)
                transport, backend, _, _ = make_transport(
                    crc_fault_handler(slave, response_number=1), mode=mode, retries=2
                )
                transport.open()
                self.assertEqual(transport.read_value(0x20001234, 4), b"\x78\x56\x34\x12")
                self.assertEqual([r["seq"] for r in slave.requests], [1, 2], "重试必须使用新序号")
                self.assertEqual(transport.state().counters, counters(
                    requests=1, attempts=2, retries=1, transactions=2,
                    xfers=4 if mode == "split" else 2, crc_errors=1, ok=1,
                ))
                self.assertTrue(transport.ready())
                self.assertIsNone(transport.state().last_error)

    def test_crc_error_exhausts_retries_and_keeps_transport_usable(self):
        slave = FakeSpiSlave(basic_reply)

        def handler(tx: bytes, index: int) -> bytes:
            rx = slave.on_xfer(tx, index)
            if is_response_phase(tx):
                offset = response_offset(tx)
                body = bytearray(rx)
                body[offset + 10] ^= 0xFF
                rx = bytes(body)
            return rx

        transport, backend, _, _ = make_transport(handler, retries=1)
        transport.open()
        with self.assertRaises(st.SpiFramingError) as ctx:
            transport.ping()
        self.assertEqual(ctx.exception.kind, "crc")
        self.assertTrue(ctx.exception.retryable)
        self.assertEqual([r["seq"] for r in slave.requests], [1, 2])
        self.assertEqual(transport.state().counters, counters(
            requests=1, attempts=2, retries=1, transactions=2, xfers=4,
            crc_errors=2, failed=1,
        ))
        state = transport.state()
        self.assertTrue(state.ready)
        self.assertFalse(state.faulted)
        self.assertIn("SpiFramingError", state.last_error or "")
        # 之后仍可正常请求，序号继续递增
        slave_ok = FakeSpiSlave(basic_reply)
        transport._backend.handler = slave_ok.on_xfer  # 替换从机行为，同一传输继续工作
        self.assertTrue(transport.ping())
        self.assertEqual(transport.state().counters["ok"], 1)
        self.assertEqual(transport.state().counters["failed"], 1)

    def test_backend_timeout_retries_then_succeeds(self):
        for mode in ("split", "single"):
            with self.subTest(mode=mode):
                slave = FakeSpiSlave(basic_reply)
                state = {"timeouts": 0}

                def handler(tx: bytes, index: int) -> bytes:
                    # 第一次尝试在请求相位直接抛 TimeoutError（后端主动报告超时）
                    if is_request_phase(tx) and state["timeouts"] == 0 and index == 0:
                        state["timeouts"] += 1
                        raise TimeoutError("fake slave 不应答")
                    return slave.on_xfer(tx, index)

                transport, backend, _, _ = make_transport(handler, mode=mode, retries=2)
                transport.open()
                self.assertTrue(transport.ping())
                self.assertEqual(transport.state().counters, counters(
                    requests=1, attempts=2, retries=1, transactions=2,
                    xfers=3 if mode == "split" else 2, timeouts=1, ok=1,
                ))
                self.assertEqual([r["seq"] for r in slave.requests], [2], "只有重试到达了从机")

    def test_backend_timeouts_exhaust_retries_and_per_call_override(self):
        def handler(tx: bytes, index: int) -> bytes:
            raise TimeoutError("no response")

        transport, backend, _, _ = make_transport(handler, retries=5, timeout_s=0.5)
        transport.open()
        with self.assertRaises(st.SpiTimeoutError) as ctx:
            transport.xfer(wire.CMD_PING, retries=1)
        self.assertTrue(ctx.exception.retryable)
        self.assertEqual(ctx.exception.counter, "timeouts")
        self.assertEqual(transport.state().counters, counters(
            requests=1, attempts=2, retries=1, transactions=2, xfers=2,
            timeouts=2, failed=1,
        ))
        with self.assertRaises(st.SpiTimeoutError):
            transport.xfer(wire.CMD_PING, retries=0)
        self.assertEqual(transport.state().counters, counters(
            requests=2, attempts=3, retries=1, transactions=3, xfers=3,
            timeouts=3, failed=2,
        ))
        self.assertTrue(transport.ready(), "后端主动超时不会置 faulted")
        self.assertEqual(len(backend.calls), 3, "每次后端超时仍是一次已发起的 CS 相位")

    def test_hard_timeout_faults_until_reopen(self):
        slave = FakeSpiSlave(basic_reply)
        state = {"slow": True}

        def handler(tx: bytes, index: int) -> bytes:
            rx = slave.on_xfer(tx, index)
            if is_response_phase(tx) and state["slow"]:
                time.sleep(0.15)  # 远超主机 0.02s 硬时限，模拟内核/从机卡住
            return rx

        transport, backend, _, _ = make_transport(handler, timeout_s=0.02, retries=2)
        transport.open()
        started = time.monotonic()
        with self.assertRaises(st.SpiTimeoutError) as ctx:
            transport.ping()
        elapsed = time.monotonic() - started
        self.assertFalse(ctx.exception.retryable, "主机硬超时不可重试")
        self.assertGreaterEqual(elapsed, 0.01)
        self.assertLess(elapsed, 0.12, "不能在主机时限外等待慢从机完成（慢从机需 0.15s）")
        self.assertEqual(transport.state().counters, counters(
            requests=1, attempts=1, transactions=1, xfers=2,
            timeouts=1, faults=1, failed=1,
        ))
        state_now = transport.state()
        self.assertTrue(state_now.faulted)
        self.assertFalse(state_now.ready)
        self.assertFalse(transport.ready())
        self.assertIn("阻塞", state_now.fault_reason or "")
        self.assertEqual(len(slave.requests), 1)
        calls = len(backend.calls)
        self.assertEqual(calls, 2)
        with self.assertRaises(st.SpiNotReadyError):
            transport.ping()
        self.assertEqual(len(backend.calls), calls, "faulted 后不得自动重试或再触碰后端")
        self.assertEqual(transport.state().counters["requests"], 1)

        time.sleep(0.17)  # 等被放弃的后台线程自然结束，避免干扰重开
        state["slow"] = False
        transport.close()
        transport.open()
        self.assertTrue(transport.ready())
        self.assertFalse(transport.state().faulted)
        self.assertTrue(transport.ping())
        self.assertEqual(transport.state().counters, counters(
            requests=1, attempts=1, transactions=1, xfers=2, ok=1,
        ))

    def test_short_response_is_retried_not_concatenated_as_stream(self):
        for mode in ("split", "single"):
            with self.subTest(mode=mode):
                slave = FakeSpiSlave(basic_reply)
                state = {"truncated": False}

                def handler(tx: bytes, index: int) -> bytes:
                    rx = slave.on_xfer(tx, index)
                    if is_response_phase(tx) and not state["truncated"]:
                        state["truncated"] = True
                        return rx[:len(rx) // 2]  # split: 256B；single: 512B
                    return rx

                transport, backend, _, _ = make_transport(handler, mode=mode, retries=2)
                transport.open()
                self.assertEqual(transport.read_value(0x20001234, 4), b"\x78\x56\x34\x12")
                self.assertEqual([r["seq"] for r in slave.requests], [1, 2])
                self.assertEqual(slave.continuations, [], "重试必须是新 REQUEST，不能当续传/流拼接")
                self.assertEqual(transport.state().counters, counters(
                    requests=1, attempts=2, retries=1, transactions=2,
                    xfers=4 if mode == "split" else 2, short_xfers=1, ok=1,
                ))
                # 重试事务必须从新的 REQUEST 槽开始（seq=2），而不是上一次残片
                if mode == "split":
                    retry_slot = backend.calls[2]
                    self.assertEqual(len(retry_slot), SLOT)
                    self.assertEqual(retry_slot[3], REQUEST)
                    self.assertEqual(struct.unpack_from("<H", retry_slot, 6)[0], 2)
                else:
                    retry_slot = backend.calls[1][:SLOT]
                    self.assertEqual(retry_slot[3], REQUEST)
                    self.assertEqual(struct.unpack_from("<H", retry_slot, 6)[0], 2)

    def test_short_request_phase_is_retried(self):
        slave = FakeSpiSlave(basic_reply)
        state = {"truncated": False}

        def handler(tx: bytes, index: int) -> bytes:
            if len(tx) == SLOT and tx != ZERO_SLOT and not state["truncated"]:
                state["truncated"] = True
                return tx[:100]  # 请求相位短读
            return slave.on_xfer(tx, index)

        transport, backend, _, _ = make_transport(handler, retries=2)
        transport.open()
        self.assertTrue(transport.ping())
        self.assertEqual(transport.state().counters, counters(
            requests=1, attempts=2, retries=1, transactions=2, xfers=3, short_xfers=1, ok=1,
        ))
        self.assertEqual(len(slave.requests), 1)
        self.assertEqual([r["seq"] for r in slave.requests], [2])

    def test_slot_sequence_mismatch_is_retried(self):
        slave = FakeSpiSlave(basic_reply)
        state = {"patched": False}

        def handler(tx: bytes, index: int) -> bytes:
            rx = slave.on_xfer(tx, index)
            if is_response_phase(tx) and not state["patched"]:
                state["patched"] = True
                offset = response_offset(tx)
                raw = rx[offset:offset + SLOT]
                _, _, _, _, _, seq, _ = struct.unpack_from("<2sBBBBHH", raw, 0)
                rx = rewrite_response_slot(rx, tx, seq=(seq + 1) & 0xFFFF)
            return rx

        transport, _, _, _ = make_transport(handler, retries=2)
        transport.open()
        self.assertTrue(transport.ping())
        self.assertEqual([r["seq"] for r in slave.requests], [1, 2])
        self.assertEqual(transport.state().counters, counters(
            requests=1, attempts=2, retries=1, transactions=2, xfers=4,
            sequence_errors=1, ok=1,
        ))

    def test_inner_agent_frame_sequence_mismatch_is_retried(self):
        state = {"patched": False}

        def reply(req: dict) -> bytes:
            if not state["patched"]:
                state["patched"] = True
                return v2_frame(wire.CMD_ACK, (req["seq"] + 1) & 0xFFFF, bytes([req["command"], 0]))
            return ack_frame(req)

        slave = FakeSpiSlave(reply)
        transport, _, _, _ = make_transport(slave.on_xfer, retries=2)
        transport.open()
        self.assertTrue(transport.ping())
        self.assertEqual([r["seq"] for r in slave.requests], [1, 2])
        self.assertEqual(transport.state().counters, counters(
            requests=1, attempts=2, retries=1, transactions=2, xfers=4,
            sequence_errors=1, ok=1,
        ))

    def test_wrong_response_command_is_protocol_error_without_retry(self):
        cases = [
            ("unexpected_command", lambda req: v2_frame(wire.CMD_STATS, req["seq"], b"")),
            ("ack_ok_when_value_expected", lambda req: ack_frame(req)),
            ("unsolicited_group_sample", lambda req: v2_frame(wire.CMD_GROUP_SAMPLE, req["seq"], b"\x00" * 20)),
            ("unsolicited_log_event", lambda req: v2_frame(wire.CMD_LOG_EVENT, req["seq"], b"\x00" * 16)),
        ]
        for name, reply in cases:
            with self.subTest(case=name):
                slave = FakeSpiSlave(reply)
                transport, backend, _, _ = make_transport(slave.on_xfer, retries=2)
                transport.open()
                with self.assertRaises(st.SpiProtocolError):
                    transport.read_value(0x20000000, 4)
                self.assertEqual(len(slave.requests), 1)
                self.assertEqual(transport.state().counters, counters(
                    requests=1, attempts=1, transactions=1, xfers=2, protocol_errors=1, failed=1,
                ))
                self.assertTrue(transport.ready())

    def test_malformed_response_slots_are_retried_then_succeed(self):
        cases = [
            ("magic", {"magic": b"XP"}, "bad_frames"),
            ("version", {"version": 2}, "bad_frames"),
            ("type", {"kind": REQUEST}, "bad_frames"),
            ("flags", {"flags": 0x02}, "bad_frames"),
            ("reserved", {"reserved": 1}, "bad_frames"),
            ("length", {"payload": b"", "length": 501}, "bad_frames"),
            ("crc", None, "crc_errors"),
        ]
        for mode in ("split", "single"):
            for name, changes, counter_name in cases:
                with self.subTest(mode=mode, case=name):
                    slave = FakeSpiSlave(basic_reply)
                    state = {"mutated": False}

                    def handler(tx: bytes, index: int) -> bytes:
                        rx = slave.on_xfer(tx, index)
                        if is_response_phase(tx) and not state["mutated"]:
                            state["mutated"] = True
                            if changes is None:
                                offset = response_offset(tx)
                                body = bytearray(rx)
                                body[offset + 10] ^= 0xFF
                                rx = bytes(body)
                            else:
                                rx = rewrite_response_slot(rx, tx, **changes)
                        return rx

                    transport, _, _, _ = make_transport(handler, mode=mode, retries=2)
                    transport.open()
                    self.assertTrue(transport.ping())
                    self.assertEqual([r["seq"] for r in slave.requests], [1, 2])
                    self.assertEqual(transport.state().counters, counters(
                        requests=1, attempts=2, retries=1, transactions=2,
                        xfers=4 if mode == "split" else 2, ok=1, **{counter_name: 1},
                    ))
                    self.assertTrue(transport.ready())


# ---------------------------------------------------------------------------
# 响应分片（从机拆槽，主机以 CONTINUE 显式取回；非字节流拼接）
# ---------------------------------------------------------------------------

class FragmentationTests(unittest.TestCase):
    def test_fragmented_response_reassembled_with_continuation_slots(self):
        payload = bytes((index * 7) % 256 for index in range(300))
        for mode in ("split", "single"):
            with self.subTest(mode=mode):
                slave = FakeSpiSlave(
                    lambda req, payload=payload: v2_frame(wire.CMD_READ_VALUE, req["seq"], payload),
                    chunk_size=128,
                )
                transport, backend, sleeps, _ = make_transport(slave.on_xfer, mode=mode, gap=0.001)
                transport.open()
                result = transport.xfer(
                    wire.CMD_READ, struct.pack("<IB", 0x20000000, 4), expect=wire.CMD_READ_VALUE
                )
                self.assertEqual(result, payload)
                self.assertEqual(len(slave.requests), 1)
                self.assertEqual(slave.continuations, [1, 1], "同一请求的每个续传复用本次序号")
                self.assertEqual(transport.state().counters, counters(
                    requests=1, attempts=1, transactions=3, continuations=2,
                    xfers=6 if mode == "split" else 3, ok=1,
                ))
                if mode == "split":
                    self.assertEqual([len(call) for call in backend.calls], [SLOT] * 6)
                    self.assertEqual(sleeps, [0.001] * 3, "每个槽交换（含续传）各等待一次 gap")
                    kinds = [backend.calls[0][3], backend.calls[2][3], backend.calls[4][3]]
                    self.assertEqual(kinds, [REQUEST, CONTINUE, CONTINUE])
                    for index in (1, 3, 5):
                        self.assertEqual(backend.calls[index], ZERO_SLOT)
                    for index in (2, 4):
                        self.assertEqual(struct.unpack_from("<H", backend.calls[index], 8)[0], 0, "CONTINUE 负载为空")
                        self.assertEqual(struct.unpack_from("<H", backend.calls[index], 6)[0], 1)
                else:
                    self.assertEqual([len(call) for call in backend.calls], [XFER] * 3)
                    self.assertEqual(sleeps, [])
                    self.assertEqual([call[3] for call in backend.calls], [REQUEST, CONTINUE, CONTINUE])
                    for call in backend.calls:
                        self.assertEqual(call[SLOT:], ZERO_SLOT)

    def test_fragment_crc_error_restarts_whole_request(self):
        payload = bytes((index * 5 + 1) % 256 for index in range(300))
        for mode in ("split", "single"):
            with self.subTest(mode=mode):
                slave = FakeSpiSlave(
                    lambda req, payload=payload: v2_frame(wire.CMD_READ_VALUE, req["seq"], payload),
                    chunk_size=128,
                )
                state = {"responses": 0, "done": False}

                def handler(tx: bytes, index: int) -> bytes:
                    rx = slave.on_xfer(tx, index)
                    if is_response_phase(tx):
                        state["responses"] += 1
                        if state["responses"] == 2 and not state["done"]:
                            state["done"] = True
                            offset = response_offset(tx)
                            body = bytearray(rx)
                            body[offset + 10] ^= 0xFF  # 第一轮的第 2 个分片坏 CRC
                            rx = bytes(body)
                    return rx

                transport, backend, _, _ = make_transport(handler, mode=mode, gap=0.0, retries=2)
                transport.open()
                result = transport.xfer(
                    wire.CMD_READ, struct.pack("<IB", 0x20000000, 4), expect=wire.CMD_READ_VALUE
                )
                self.assertEqual(result, payload, "坏分片必须丢弃整轮，再从新 REQUEST 完整重取")
                self.assertEqual([r["seq"] for r in slave.requests], [1, 2])
                # 第 1 轮：REQ + 1 个 CONTINUE（第 2 片坏）；第 2 轮：REQ + 2 个 CONTINUE
                self.assertEqual(len(slave.continuations), 3)
                self.assertEqual(transport.state().counters, counters(
                    requests=1, attempts=2, retries=1, transactions=5, continuations=3,
                    xfers=10 if mode == "split" else 5, crc_errors=1, ok=1,
                ))

    def test_too_many_response_fragments_rejected(self):
        # 应答 v2 帧 486B；chunk=100 => 5 个响应槽，超过主机上限 4 个槽
        slave = FakeSpiSlave(
            lambda req: v2_frame(wire.CMD_READ_VALUE, req["seq"], b"x" * 480),
            chunk_size=100,
        )
        transport, backend, _, _ = make_transport(slave.on_xfer, retries=0, gap=0.0)
        transport.open()
        with self.assertRaises(st.SpiFramingError) as ctx:
            transport.xfer(wire.CMD_READ, struct.pack("<IB", 0x20000000, 4), expect=wire.CMD_READ_VALUE)
        self.assertEqual(ctx.exception.kind, "fragments")
        self.assertTrue(ctx.exception.retryable)
        self.assertEqual(transport.state().counters, counters(
            requests=1, attempts=1, transactions=4, continuations=3, xfers=8,
            bad_frames=1, failed=1,
        ))
        self.assertEqual(len(slave.continuations), 3)
        self.assertTrue(transport.ready())

    def test_continuation_sequence_mismatch_retries_whole_request(self):
        payload = bytes(range(200))
        slave = FakeSpiSlave(
            lambda req: v2_frame(wire.CMD_READ_VALUE, req["seq"], payload),
            chunk_size=100,
        )
        state = {"patched": False}

        def handler(tx: bytes, index: int) -> bytes:
            rx = slave.on_xfer(tx, index)
            if is_response_phase(tx) and not state["patched"] and len(slave.continuations) == 1:
                state["patched"] = True
                rx = rewrite_response_slot(rx, tx, seq=99)  # 第 2 片响应槽序号错误
            return rx

        transport, backend, _, _ = make_transport(handler, retries=2)
        transport.open()
        result = transport.xfer(wire.CMD_READ, struct.pack("<IB", 0x20000000, 4), expect=wire.CMD_READ_VALUE)
        self.assertEqual(result, payload)
        self.assertEqual([r["seq"] for r in slave.requests], [1, 2])
        self.assertEqual(transport.state().counters["sequence_errors"], 1)
        self.assertEqual(transport.state().counters["ok"], 1)
        self.assertEqual(transport.state().counters["continuations"], 3)


if __name__ == "__main__":
    unittest.main(verbosity=2)
