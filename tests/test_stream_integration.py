"""End-to-end Agent v2 tests with the real C port and no physical peripherals."""

import asyncio
from contextlib import contextmanager
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
from uuid import uuid4

from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "gateway"))

from smartcar_debug.agent_transport import Rejected
from smartcar_debug.app import create_app
from smartcar_debug.index import Variable
from smartcar_debug.mock import demo_index
from smartcar_debug.serial_device import SerialTransport
from smartcar_debug.settings import Settings, SpiBus
from smartcar_debug.spi_device import SpiAgentTransport
from smartcar_debug.store import Store


CC = shutil.which(os.environ.get("CC", "gcc")) or shutil.which("cc") or shutil.which("clang")
CODE = ROOT / "E18/code"
CORE = CODE / "core" if (CODE / "core").is_dir() else CODE
PORT = CODE / "port/stream"
API = "/api/v1"
INDEX = demo_index("mcu-links")


def u32(offset=0):
    return Variable(f"{offset:032x}", "word", "app.c", "", "global", 1, 0x20000000 + offset,
                    4, "unsigned", "uint32_t", ".data", offset < 64, True)


class PipeController:
    def __init__(self, exe):
        self.exe = exe
        self.process = None

    def open(self, config):
        self.config = config
        self.process = subprocess.Popen([self.exe, "spi", INDEX["build_id"]],
                                        stdin=subprocess.PIPE, stdout=subprocess.PIPE)

    def close(self):
        if self.process is None:
            return
        process, self.process = self.process, None
        process.stdin.close()
        try:
            process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=2)
        finally:
            process.stdout.close()

    def xfer(self, tx):
        self.process.stdin.write(tx)
        self.process.stdin.flush()
        return self.process.stdout.read(512)


@contextmanager
def uart_peer(exe, mode="uart"):
    import pty
    import tty

    master, slave = pty.openpty()
    tty.setraw(slave)
    process = subprocess.Popen([exe, mode, INDEX["build_id"]], stdin=master, stdout=master)
    try:
        yield os.ttyname(slave)
    finally:
        os.close(master)
        os.close(slave)
        try:
            process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=2)


@unittest.skipUnless(CC, "C compiler needed for firmware simulation")
class StreamIntegrationTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.exe = Path(tmp.name, "stream.exe")
        subprocess.run([CC, "-std=c99", "-O2", "-Wall", "-Wextra", "-Werror",
                        "-I", CORE, "-I", PORT, CORE / "agent.c", PORT / "smartcar_port.c",
                        CODE / "tests/stream_demo.c", "-o", cls.exe],
                       cwd=tmp.name, check=True, timeout=60)

    def setUp(self):
        self.data = Path(self.enterContext(tempfile.TemporaryDirectory()))
        store = Store(self.data)
        try:
            store.insert(INDEX, "simulation")
        finally:
            store.db.close()

    async def exercise(self, link):
        try:
            await link.connect()
            self.assertEqual(link.build_id, INDEX["build_id"])
            self.assertEqual(await link.read(u32(), "little"), (1234).to_bytes(4, "little"))
            self.assertEqual(await link.write(u32(), (9876).to_bytes(4, "little"), "little"), 9876)
            self.assertEqual(await link.read(u32(64), "little"), (1).to_bytes(4, "little"))
            with self.assertRaises(Rejected):
                await link.write(u32(64), bytes(4), "little")
            a, b = u32(), u32(68)
            await link.configure({a.key: (a, 20), b.key: (b, 10)})
            samples = []
            for _ in range(150):
                await asyncio.sleep(.01)
                samples.extend(link.samples())
                if any(s[0] == a.key for s in samples) and len({s[3] for s in samples if s[0] == b.key}) >= 4:
                    break
            self.assertTrue(any(s[0] == a.key and s[3] == 9876 for s in samples))
            self.assertGreaterEqual(len({s[3] for s in samples if s[0] == b.key}), 4)
            self.assertGreater(link.link_stats["rx_bytes_per_second"], 0)
            self.assertGreater(link.link_stats["tx_bytes_per_second"], 0)
            self.assertEqual(link.link_budget is None, link.transport == "usb_cdc")
            if link.link_budget:
                self.assertEqual(link.link_budget["sample_bytes_per_second"],
                                 4650 if link.transport == "uart" else 4350)
                self.assertEqual(link.link_budget["sample_frames_per_second"], 150)
            await link.configure({})
        finally:
            await link.close()

    def test_pipelined_spi_reads_writes_and_unsolicited_samples(self):
        async def run():
            await self.exercise(SpiAgentTransport(SpiBus(0, 0), backend=PipeController(self.exe)))
        asyncio.run(run())

    @unittest.skipUnless(sys.platform.startswith("linux"), "requires a PTY pair")
    def test_uart_and_cdc_use_the_same_cobs_firmware(self):
        async def run(tty, kind):
            await self.exercise(SerialTransport(tty, 115200, transport=kind))
        for kind in ("uart", "usb_cdc"):
            with self.subTest(kind=kind), uart_peer(self.exe, "cdc" if kind == "usb_cdc" else "uart") as tty:
                asyncio.run(run(tty, kind))

    def online(self, client):
        last = None
        for _ in range(180):
            last = client.get(API + "/workspace").json()
            if last["devices"] and last["devices"][0]["online"]:
                return last["devices"][0]
            time.sleep(.02)
        self.fail(str(client.get(API + "/health").json()["managed"]))

    def change(self, client, device, action, **fields):
        state = client.get(API + "/workspace").json()
        req = dict(device_id=device["device_id"], session_id=device["session_id"],
                   base_revision=state["revision"], request_id=uuid4().hex, client_id="stream-test",
                   action=action, **fields)
        return client.post(API + "/workspace", json=req)

    def check_plan(self, client, device):
        self.assertEqual(device["active_index"], INDEX["digest"])
        key = INDEX["variables"][0]["key"]
        updated = self.change(client, device, "plot", key=key, period=20)
        self.assertEqual(updated.status_code, 200, updated.text)
        latest = None
        for _ in range(100):
            values = client.get(API + "/latest").json().get(device["device_id"], {}).get("values", {})
            latest = values.get(key)
            if latest is not None:
                break
            time.sleep(.02)
        self.assertEqual(latest, 1234)
        before = client.get(API + "/workspace").json()
        blocked = self.change(client, device, "plot", key=key, period=1)
        self.assertEqual(blocked.status_code, 422, blocked.text)
        self.assertIn("预算", blocked.text)
        after = client.get(API + "/workspace").json()
        self.assertEqual(after["revision"], before["revision"])
        self.assertEqual(after["devices"][0]["generation"], before["devices"][0]["generation"])
        self.assertEqual(after["devices"][0]["link_budget"]["sample_bytes_per_second"],
                         1550 if device["transport"] == "uart" else 1450)
        self.assertTrue(after["devices"][0]["online"])

    def test_managed_spi_fixed_endpoint_recovers_with_fresh_session(self):
        cfg = Settings(mode="edge", edge_id="car-spi", spi=SpiBus(0, 1), data_dir=self.data,
                       retention_enabled=False)
        with patch("smartcar_debug.spi_device._ExclusiveSpidev", side_effect=lambda: PipeController(self.exe)), \
                TestClient(create_app(cfg)) as client:
            first = self.online(client)
            self.assertEqual(first["transport"], "spi")
            self.check_plan(client, first)
            target = dict(device_id=first["device_id"], session_id=first["session_id"])
            self.assertEqual(self.change(client, first, "disconnect").status_code, 200)
            self.assertTrue(client.get(API + "/health").json()["managed"]["paused"])
            self.assertEqual(client.post(API + "/managed/recover", json=target).status_code, 200)
            second = self.online(client)
            self.assertEqual(first["device_id"], second["device_id"])
            self.assertEqual(second["active_index"], INDEX["digest"])
            self.assertNotEqual(first["session_id"], second["session_id"])
            self.assertEqual(client.post(API + "/managed/recover", json=target).status_code, 409)

    @unittest.skipUnless(sys.platform.startswith("linux"), "requires a PTY pair")
    def test_manual_uart_reconnect_keeps_baud_and_identity(self):
        with uart_peer(self.exe) as tty:
            entry = {"name": "test-uart", "port": tty, "stable_id": "fixture-serial"}
            cfg = Settings(data_dir=self.data, retention_enabled=False)
            with patch("smartcar_debug.workbench.ports", return_value=[entry]), \
                    TestClient(create_app(cfg)) as client:
                result = client.post(API + "/connect", json=dict(entry, transport="uart", baud=230400))
                self.assertEqual(result.status_code, 200, result.text)
                device = self.online(client)
                self.assertEqual(device["source_transport"], "uart")
                self.assertEqual(device["link_budget"]["baud"], 230400)
                self.check_plan(client, device)
                conflict = client.post(API + "/connect", json=dict(entry, transport="usb_cdc"))
                self.assertEqual(conflict.status_code, 422)
                result = client.post(API + "/devices/" + device["device_id"] + "/reconnect",
                                     json={"session_id": device["session_id"]})
                self.assertEqual(result.status_code, 200, result.text)
                second = self.online(client)
                self.assertEqual(second["device_id"], device["device_id"])
                self.assertNotEqual(second["session_id"], device["session_id"])
                self.assertEqual(second["link_budget"]["baud"], 230400)
                self.assertEqual(second["source_transport"], "uart")

    @unittest.skipUnless(sys.platform.startswith("linux"), "requires a PTY pair")
    def test_managed_uart_with_no_usb_enumeration(self):
        with uart_peer(self.exe) as tty:
            cfg = Settings(mode="edge", edge_id="car-uart", serial_transport="uart",
                           serial_port=tty, data_dir=self.data, retention_enabled=False)
            with patch("smartcar_debug.workbench.ports", return_value=[]), TestClient(create_app(cfg)) as client:
                device = self.online(client)
                self.assertEqual(device["link_budget"]["baud"], 115200)
                self.assertEqual(device["transport"], "uart")
                self.check_plan(client, device)
