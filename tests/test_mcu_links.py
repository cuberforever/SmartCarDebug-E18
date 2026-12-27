"""Transport admission, physical ownership and simulated SPI failure cases."""

import asyncio
from pathlib import Path
import struct
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "gateway"))

from smartcar_debug import agent_protocol as wire
from smartcar_debug.app import create_app
from smartcar_debug.edge_targets import split_targets
from smartcar_debug.index import Variable
from smartcar_debug.link_budget import LinkBudget, LinkMeter
from smartcar_debug.preflight import check_settings
from smartcar_debug.serial_device import SerialTransport
from smartcar_debug.settings import Settings, SpiBus
from smartcar_debug.spi_device import SpiAgentTransport, response_frames
from smartcar_debug.spi_transport import SpiFramingError, decode_slot, encode_slot
from smartcar_debug.target import SerialTarget


def field(i=0):
    return Variable(f"{i:032x}", f"v{i}", "main.c", "", "global", 1,
                    0x20000000 + 4 * i, 4, "unsigned", "uint32_t", ".data", True, True)


def plan(*periods):
    return {field(i).key: (field(i), period) for i, period in enumerate(periods)}


class UartFrameTest(unittest.TestCase):
    def test_size_extremes_crc_inside_cobs_and_resync(self):
        for data in (b"", b"\0" * 480, b"\x7e" * 480, bytes(range(256))):
            plain = wire.build_frame(wire.CMD_WRITE, 123, data)
            tx = wire.uart_encode(plain)
            self.assertTrue(tx.endswith(b"\0"))
            self.assertNotIn(b"\0", tx[:-1])
            decoder = wire.CobsDecoder(wire.UART_MAX_FRAME)
            self.assertEqual(decoder.feed(tx[:3]), [])
            received = decoder.feed(tx[3:])[0]
            self.assertEqual(wire.uart_decode(received), wire.cobs_decode(plain[:-1]))
            self.assertIsNone(wire.uart_decode(received[:-1] + bytes([received[-1] ^ 1])))
            self.assertIsNone(wire.uart_decode(wire.cobs_decode(plain[:-1])))
            self.assertEqual(decoder.feed(b"\x01" * 700 + b"\0" + tx), [received])
        with self.assertRaises(wire.ProtocolError):
            wire.uart_encode(b"\x11\x22")

    def test_crc_matches_spi_reference_and_bit_errors_do_not_enter_session(self):
        from smartcar_debug.spi_transport import crc16_ccitt_false
        frame = wire.build_frame(wire.CMD_HELLO, 0xff)
        checked = wire.cobs_decode(wire.uart_encode(frame)[:-1])
        raw = wire.cobs_decode(frame[:-1])
        self.assertEqual(checked, raw + struct.pack("<H", crc16_ccitt_false(raw)))
        for offset in range(len(checked) * 8):
            changed = bytearray(checked)
            changed[offset // 8] ^= 1 << (offset % 8)
            self.assertIsNone(wire.uart_decode(bytes(changed)))


class ConfigTest(unittest.TestCase):
    def test_examples_and_split_keep_only_one_spi_owner(self):
        for name in ("edge", "uart", "spi", "two-devices"):
            cfg = Settings.load(ROOT / f"deploy/linux/{name}.toml.example")
            self.assertTrue(cfg.managed_device)
            self.assertEqual(cfg.mcu_transport, name if name in ("uart", "spi") else "usb_cdc")
        settings = Settings(mode="edge", edge_id="track", two_devices=True,
                            local_socket="/tmp/app.sock", spi=SpiBus(bus=2, device=1))
        mcu, linux, targets = split_targets(settings)
        self.assertEqual(mcu.spi.path, "/dev/spidev2.1")
        self.assertEqual(mcu.mcu_transport, "spi")
        self.assertFalse(mcu.local_socket)
        self.assertIsNone(linux.spi)
        self.assertFalse(linux.serial_port)
        self.assertEqual([x["kind"] for x in targets], ["mcu", "linux"])

    def test_spi_setup_rejects_ambiguous_and_untrusted_selection(self):
        for kwargs in [{}, {"mode": "edge", "local_socket": "/tmp/app.sock"},
                       {"mode": "edge", "demo": True}, {"mode": "edge", "serial_port": "/dev/ttyS1"},
                       {"mode": "edge", "serial_transport": "uart"}]:
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                Settings(spi=SpiBus(0, 0), **kwargs)
        for table in [True, [], {}, {"bus": 0}, {"bus": 0, "device": False},
                      {"bus": 0, "device": 1, "path": "/dev/mem"},
                      {"bus": -1, "device": 1}, {"bus": 0, "device": 0, "mode": 4},
                      {"bus": 0, "device": 0, "speed_hz": 0},
                      {"bus": 0, "device": 0, "poll_us": -1}]:
            with self.subTest(table=table), self.assertRaises(ValueError):
                SpiBus.from_config(table)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp, "edge.toml")
            path.write_text('mode="edge"\nbaud=115200\n[spi]\nbus=0\ndevice=0\n', encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "baud"):
                Settings.load(path)

    def test_check_is_read_only_and_does_not_require_serial_for_spi(self):
        with tempfile.TemporaryDirectory() as tmp, patch("os.open", side_effect=AssertionError("opened device")):
            config = Settings(mode="edge", data_dir=Path(tmp), spi=SpiBus(0, 1), edge_web="off")
            report = check_settings(config)
            self.assertFalse(any("serial_port" in x for x in report["errors"]))
            self.assertTrue(any(str(c.get("name", c.get("key", ""))).startswith("spi")
                                for c in report["checks"]), report["checks"])

    def test_api_cannot_open_a_bus_or_change_a_deployed_port(self):
        async def wait(_):
            await asyncio.Event().wait()
        with tempfile.TemporaryDirectory() as tmp, patch("smartcar_debug.runtime.maintain_connection", wait):
            for cfg in [Settings(mode="edge", spi=SpiBus(0, 1), data_dir=Path(tmp, "spi")),
                        Settings(mode="edge", serial_port="/dev/ttyS2", serial_transport="uart",
                                 data_dir=Path(tmp, "uart"))]:
                with TestClient(create_app(cfg)) as client:
                    health = client.get("/api/v1/health").json()
                    self.assertIn(cfg.mcu_transport, health["capabilities"])
                    self.assertEqual(health["managed"]["transport"], cfg.mcu_transport)
                    if cfg.spi:
                        self.assertEqual(client.get("/api/v1/ports").json(), [])
                    for body in [dict(port="/dev/ttyS2", transport="usb_cdc"),
                                 dict(port="/dev/ttyS2", transport="uart", baud=460800),
                                 dict(port="/dev/spidev0.1", transport="spi")]:
                        self.assertEqual(client.post("/api/v1/connect", json=body).status_code, 403)
            with TestClient(create_app(Settings(data_dir=Path(tmp, "host")))) as client:
                self.assertIn("uart", client.get("/api/v1/health").json()["capabilities"])
                for kind in ["spi", "tcp", 42, None]:
                    self.assertEqual(client.post("/api/v1/connect", json={"transport": kind}).status_code, 422)
                for bad in [True, 0, 4_000_001, 1.25, "115200"]:
                    self.assertEqual(client.post("/api/v1/connect", json={"baud": bad}).status_code, 422)


class BudgetTest(unittest.IsolatedAsyncioTestCase):
    async def test_uart_8n1_grouping_and_reject_before_any_hardware_change(self):
        agent = SerialTransport("test", 115200, transport="uart")
        self.addAsyncCleanup(agent.close)
        agent.online = True
        agent.slots = 32
        agent.max_groups = 4
        agent.command = AsyncMock()
        await agent.configure(plan(5, 5))
        self.assertEqual(agent.link_budget["max_bytes_per_second"], 8640)
        self.assertEqual(agent.link_budget["sample_bytes_per_second"], 7000)
        self.assertEqual(agent.link_budget["sample_frames_per_second"], 200)
        previous = agent.generation
        agent.command.reset_mock()
        with self.assertRaisesRegex(ValueError, "至少 4 ms"):
            await agent.configure(plan(1))
        with self.assertRaisesRegex(ValueError, "合并"):
            await agent.configure(plan(4, 5))
        self.assertEqual(agent.generation, previous)
        self.assertEqual(agent.current, plan(5, 5))
        agent.command.assert_not_called()
        await agent.configure({})
        self.assertEqual(agent.link_budget["utilization"], 0)

    async def test_uart_does_not_use_the_cdc_wake_or_apply_uart_limit_to_cdc(self):
        with patch("smartcar_debug.serial_device.serial.Serial") as serial, \
                patch.object(wire, "wake_cdc_port") as wake:
            uart = SerialTransport("COM7", 230400, transport="uart")
            self.assertIs(uart._open(), serial.return_value)
            wake.assert_not_called()
            self.assertEqual(uart.link_budget["max_bytes_per_second"], 17280)
            cdc = SerialTransport("COM7", 1200)
            cdc._open()
            wake.assert_called_once_with(serial.return_value)
            self.assertIsNone(cdc.link_budget)
            cdc.online, cdc.slots, cdc.max_groups = True, 32, 4
            cdc.command = AsyncMock()
            await cdc.configure(plan(1))
            cdc.command.assert_awaited_once()
            await cdc.close()
            await uart.close()

    async def test_spi_accounts_for_wire_time_and_software_gap(self):
        link = LinkBudget.spi(4_000_000, 1000)
        self.assertEqual(link.max_bytes_per_second, 185276)
        self.assertAlmostEqual(link.polls_per_second, 370.553, places=3)
        with self.assertRaisesRegex(ValueError, "轮询预算"):
            link.describe({1: (field(),)}, check=True)
        self.assertLess(link.describe({3: (field(),), 4: (field(1),)}, check=True)["utilization"], 1)
        self.assertGreater(LinkBudget.spi(12_000_000, 0).polls_per_second, 2000)

    def test_meter_expires_and_ignores_idle_padding(self):
        m = LinkMeter()
        with patch("smartcar_debug.link_budget.time.monotonic_ns") as clock:
            clock.return_value = 0
            m.record(rx=58, tx=8, frames=2, slots=1)
            clock.return_value = 900_000_000
            m.record(slots=1)
            self.assertEqual(m.snapshot(), dict(rx_bytes_per_second=58, tx_bytes_per_second=8,
                                                rx_frames_per_second=2, spi_slots_per_second=2))
            clock.return_value = 1_000_000_000
            self.assertEqual(m.snapshot()["rx_bytes_per_second"], 0)
            self.assertEqual(m.snapshot()["spi_slots_per_second"], 1)
            clock.return_value = 2_000_000_000
            self.assertFalse(any(m.snapshot().values()))


class FakeSlave:
    """The MISO slot always predates the simultaneous MOSI request."""
    def __init__(self):
        self.closed = False
        self.seen = []
        self.sequence = 65534
        self.pending = b""
        self.corrupt = False
        self.blocked = threading.Event()
        self.unblock = threading.Event()
        self.stall = False
        self.bad_write_ack = False

    def open(self, config):
        self.config = config

    def close(self):
        self.closed = True

    def xfer(self, tx):
        if self.stall:
            self.blocked.set()
            self.unblock.wait(3)
        slot = decode_slot(tx, expected_kind=1)
        raw = encode_slot(2, self.sequence, self.pending)
        self.sequence = (self.sequence + 1) & 65535
        self.pending = b""
        if slot.payload:
            frame = wire.parse_frame(wire.cobs_decode(slot.payload[:-1]))
            self.seen.append(frame.command)
            self.pending = wire.build_frame(wire.CMD_ACK, frame.sequence, bytes([frame.command, 0]))
            if frame.command == wire.CMD_HELLO:
                caps = wire.CAPS.pack(32, 0, 7, 4, 1, 32, 480, bytes(range(16)), 123)
                self.pending += wire.build_frame(wire.CMD_CAPS, frame.sequence, caps)
            if frame.command == wire.CMD_WRITE and self.bad_write_ack:
                self.pending = b""
        if self.corrupt:
            return raw[:10] + bytes([raw[10] ^ 1]) + raw[11:]
        return raw


class SpiTest(unittest.IsolatedAsyncioTestCase):
    async def connect(self):
        self.bus = FakeSlave()
        self.link = SpiAgentTransport(SpiBus(0, 0, poll_us=2000), backend=self.bus)
        self.addAsyncCleanup(self.link.close)
        await self.link.connect()

    async def test_ack_and_caps_batch_wraparound_control_and_shutdown(self):
        await self.connect()
        self.assertTrue(self.link.online)
        self.assertEqual(self.link.build_id, bytes(range(16)).hex())
        await self.link.command(wire.CMD_PING)
        self.assertEqual(self.bus.seen, [wire.CMD_HELLO, wire.CMD_PING])
        self.assertEqual(self.link.counters["spi_gaps"], 0)
        self.assertEqual(self.link.link_stats["rx_frames_per_second"], 3)
        self.assertLess(self.link.link_stats["rx_bytes_per_second"], 512)
        await self.link.close()
        await self.link.close()
        self.assertTrue(self.bus.closed)
        self.assertFalse(self.link._worker.is_alive())

    async def test_ambiguous_write_ack_is_never_replayed(self):
        await self.connect()
        self.bus.bad_write_ack = True
        with self.assertRaises(TimeoutError):
            await self.link.command(wire.CMD_WRITE, struct.pack("<IBI", 0x20000000, 4, 5), timeout=0.06)
        self.assertEqual(self.bus.seen.count(wire.CMD_WRITE), 1)
        self.assertFalse(self.link.pending)

    async def test_stalled_driver_cannot_send_a_late_trigger_or_close_while_running(self):
        await self.connect()
        self.bus.stall = True
        self.assertTrue(await asyncio.to_thread(self.bus.blocked.wait, 1))
        try:
            self.link.IO_TIMEOUT = 0.06
            with self.assertRaises(TimeoutError):
                await self.link.command(wire.CMD_TRIGGER, b"once", deadline=time.monotonic() + 0.03)
            self.assertFalse(self.bus.closed)
        finally:
            self.bus.unblock.set()
            await self.link.close()
        self.assertTrue(self.bus.closed)
        self.assertNotIn(wire.CMD_TRIGGER, self.bus.seen)

    async def test_deadline_checked_again_immediately_before_clocking_mosi(self):
        await self.connect()
        self.bus.stall = True
        self.assertTrue(await asyncio.to_thread(self.bus.blocked.wait, 1))
        try:
            task = asyncio.create_task(self.link.command(wire.CMD_TRIGGER, deadline=time.monotonic() + 0.025))
            await asyncio.sleep(0.055)
            self.bus.stall = False
            self.bus.unblock.set()
            with self.assertRaisesRegex(ValueError, "过期"):
                await task
        finally:
            self.bus.unblock.set()
        self.assertNotIn(wire.CMD_TRIGGER, self.bus.seen)
        await self.link.command(wire.CMD_PING)

    async def test_bad_crc_stops_the_worker_and_session(self):
        await self.connect()
        self.bus.corrupt = True
        for _ in range(100):
            if not self.link.online and self.bus.closed:
                break
            await asyncio.sleep(0.01)
        self.assertFalse(self.link.online)
        self.assertGreaterEqual(self.link.counters["spi_crc_errors"], self.link.MAX_BAD_SLOTS)
        self.assertTrue(self.bus.closed)

    async def test_profile_identity_checked_before_command_access(self):
        bus = FakeSlave()
        target = SerialTarget("EM_ARM", ((0x20000000, 0x20000008),), build_id="ff" * 16)
        link = SpiAgentTransport(SpiBus(0, 0), target=target, backend=bus)
        with self.assertRaisesRegex(ValueError, "build_id"):
            await link.connect()
        self.assertTrue(bus.closed)
        with self.assertRaisesRegex(ValueError, "允许区间"):
            link.validate_variable(field(4))

    def test_reject_corrupt_or_partial_batch_as_a_whole(self):
        ok = wire.build_frame(wire.CMD_PING, 1)
        batch = encode_slot(2, 8, ok * 2)
        self.assertEqual(len(response_frames(batch)[1]), 2)
        for broken in [batch[:-1], batch[:-1] + b"\x01", encode_slot(1, 0, ok),
                       encode_slot(2, 1, ok, more=True), encode_slot(2, 2, ok + b"\x02"),
                       encode_slot(2, 3, ok + b"\0"), encode_slot(2, 4, ok + b"\x03\x01\0")]:
            with self.subTest(size=len(broken)), self.assertRaises(SpiFramingError):
                response_frames(broken)
