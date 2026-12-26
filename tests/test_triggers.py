"""Operator-only triggers. No Agent is connected to physical hardware."""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from pathlib import Path
import struct
import sys
import tempfile
import time
import unittest
from unittest.mock import AsyncMock, Mock, patch

from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "gateway"))

from smartcar_debug import agent_protocol as wire
from smartcar_debug.app import create_app
from smartcar_debug.event_stream import Client
from smartcar_debug.remote import RemoteTransport
from smartcar_debug.serial_device import SerialTransport
from smartcar_debug.settings import Settings
from smartcar_debug.target import RT1064, SerialTarget

URL = "/api/v1/triggers"


class TriggerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.app = create_app(Settings(mode="host", data_dir=Path(tmp.name), demo=True,
                                       trigger_actions={"1": "发车", "2": "采集标记"}))
        self.client = self.enterContext(TestClient(self.app))
        self.bench = self.app.state.bench
        self.device = self.bench.devices["demo-a"]
        self.backend = self.device.backend
        self.target = dict(device_id="demo-a", session_id=self.backend.session, action_id=1)

    def arm(self, **extra):
        response = self.client.post(URL + "/arm", json={**self.target, **extra})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        self.assertEqual(response.json()["expires_in_ms"], 5000)
        return {**self.target, **extra, "ticket": response.json()["ticket"]}

    def fire(self, data):
        return self.client.post(URL + "/fire", json=data)

    def test_one_shot_has_no_workspace_watch_write_or_flash_side_effects(self):
        before = self.bench.snapshot()
        view = self.client.get(URL).json()
        self.assertTrue(view["enabled"] and view["demo"])
        self.assertEqual(view["actions"], [{"id": 1, "label": "发车"}, {"id": 2, "label": "采集标记"}])
        data = self.arm(action_id=2)
        self.assertNotIn(data["ticket"], str(self.bench.snapshot()))
        result = self.fire(data)
        self.assertEqual(result.json(), {"accepted": True, "request_id": 1, "demo": True})
        self.assertEqual(self.fire(data).status_code, 409)
        self.assertEqual(list(self.backend.transactions), [("TRIGGER", 2, 1)])
        self.assertFalse(self.backend.values or self.backend.flash_data or self.backend.current)
        after = self.bench.snapshot()
        for key in ("revision", "watch", "plots", "schemes", "selected", "device_schemes"):
            self.assertEqual(before[key], after[key])

    def test_two_competing_clicks_dispatch_only_once(self):
        data = self.arm()
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(self.fire, (data, data)))
        self.assertEqual(sorted(r.status_code for r in results), [200, 409])
        self.assertEqual(self.backend.counters["TRIGGER"], 1)

    def test_new_unlock_invalidates_old_ticket_and_mismatch_burns_ticket(self):
        old, new = self.arm(), self.arm()
        self.assertNotEqual(old["ticket"], new["ticket"])
        self.assertEqual(self.fire(old).status_code, 409)
        self.assertEqual(self.fire(dict(new, action_id=2)).status_code, 409)
        self.assertEqual(self.fire(new).status_code, 409)
        self.assertFalse(self.backend.transactions)

    def test_expiry_selection_revision_reboot_lease_and_offline(self):
        service = self.app.state.triggers
        now = time.monotonic()
        service.clock = lambda: now
        expired = self.arm()
        now += 5
        self.assertEqual(self.fire(expired).status_code, 409)
        for mode in ("select", "revision", "session", "build", "lease", "offline", "feature"):
            with self.subTest(mode=mode):
                data = self.arm()
                if mode == "select":
                    self.bench.config["selected"] = "demo-b"
                elif mode == "revision":
                    self.bench.config["revision"] += 2
                elif mode == "session":
                    self.backend.reconnect()
                elif mode == "build":
                    self.backend.build_id = "a" * 32
                elif mode == "lease":
                    self.device.controller = dict(session=self.backend.session, actor=("remote", "test"),
                                                  holder="remote", until=time.monotonic() + 10)
                elif mode == "offline":
                    self.backend.online = False
                else:
                    self.backend.features = 0
                self.assertEqual(self.fire(data).status_code, 409)
                self.bench.config["selected"] = "demo-a"
                self.device.controller = None
                self.backend.online = True
                self.backend.features = type(self.backend).features
                self.backend.build_id = self.device.index["build_id"]
                self.target["session_id"] = self.backend.session
        self.assertFalse(self.backend.transactions)

    def test_unknown_ack_and_rejection_consume_without_retry(self):
        for exc, expected in ((TimeoutError(), 504), (ConnectionError(), 504), (ValueError("拒绝"), 409)):
            with self.subTest(exc=exc), patch.object(self.backend, "trigger", AsyncMock(side_effect=exc)) as call:
                data = self.arm()
                response = self.fire(data)
                self.assertEqual(response.status_code, expected)
                if expected == 504:
                    self.assertIn("未知", response.json()["detail"])
                self.assertEqual(self.fire(data).status_code, 409)
                call.assert_awaited_once()

    def test_bad_json_types_actions_and_origins(self):
        route = URL + "/arm"
        for action in (True, 0, 3, 256, 1.0, None, "1", {}, []):
            response = self.client.post(route, json=dict(self.target, action_id=action))
            self.assertEqual(response.status_code, 422, response.text)
        for data in ({}, [], dict(self.target, persist=True), dict(self.target, client_id="mcp:agent")):
            self.assertEqual(self.client.post(route, json=data).status_code, 422)
        for headers in ({"Origin": "https://example.org"}, {"Host": "gateway.invalid"},
                        {"Authorization": "Bearer token"}, {"Sec-Fetch-Site": "cross-site"},
                        {"X-Forwarded-For": "127.0.0.1"}, {"Forwarded": "for=127.0.0.1"}):
            self.assertFalse(self.client.get(URL, headers=headers).json()["enabled"])
            self.assertEqual(self.client.post(route, json=self.target, headers=headers).status_code, 403)
        self.assertEqual(self.client.post(route, content="{}").status_code, 415)
        self.assertEqual(self.client.post(route, json={"key": "x" * 2048}).status_code, 413)
        self.assertFalse(self.backend.transactions)

    def test_paired_remote_edge_and_proxy_have_no_operator_access(self):
        with tempfile.TemporaryDirectory() as td:
            settings = Settings(mode="edge", data_dir=Path(td), edge_id="test-car", demo=True,
                                pairing={"test": sha256(b"token").hexdigest()})
            with TestClient(create_app(settings), base_url="https://edge.test",
                            headers={"Authorization": "Bearer token"}) as edge:
                self.assertTrue(edge.get("/api/v1/health").json()["paired"])
                self.assertFalse(edge.get(URL).json()["enabled"])
                self.assertEqual(edge.post(URL + "/arm", json=self.target).status_code, 403)
                self.assertEqual(edge.post(URL + "/fire", json=self.arm()).status_code, 403)
        remote = RemoteTransport("https://127.0.0.1", "remote", "demo", "", "")
        remote.online = True
        remote.session = "remote"
        remote.build_id = "f" * 32
        remote.features = wire.FEATURE_TRIGGER
        remote.trigger = AsyncMock()
        self.bench.add_device("proxy", "proxy", remote)
        self.bench.config["selected"] = "proxy"
        self.assertFalse(self.client.get(URL).json()["enabled"])
        denied = self.client.post(URL + "/arm", json=dict(
            self.target, device_id="proxy", session_id=remote.session))
        self.assertEqual(denied.status_code, 409)
        self.assertIn("本机", denied.json()["detail"])
        remote.trigger.assert_not_awaited()

    def test_status_only_websocket_never_enables_images_or_gets_samples(self):
        with self.client.websocket_connect("/api/v1/events?status_only=1") as ws:
            panel = ws.receive_json()
            self.assertEqual(panel["type"], "snapshot")
            self.assertEqual(set(panel), {"type", "selected", "devices", "instance_id", "revision"})
            self.assertEqual([row["device_id"] for row in panel["devices"]], [panel["selected"]])
            self.assertNotIn("writes", panel["devices"][0])
            ws.send_json({"image_device": "demo-a"})
            device = self.device
            key = next(iter(device.variables))
            change = dict(request_id="observe", client_id="test", action="watch_temporary",
                          base_revision=self.bench.config["revision"], key=key, period=1,
                          device_id=device.key, session_id=device.backend.session)
            self.assertEqual(self.client.post("/api/v1/workspace", json=change).status_code, 200)
            self.assertEqual(ws.receive_json()["type"], "snapshot")
            for _ in range(50):
                if key in device.last:
                    break
                time.sleep(0.01)
            self.assertIn(key, device.last)
            client, = self.bench.clients
            self.assertTrue(client.status_only)
            self.assertFalse(client.data)
            self.assertIsNone(client.image_device)
            self.assertFalse(self.backend.image_enabled)
        self.assertFalse(Client().status_only)


class WireAndConfigTests(unittest.IsolatedAsyncioTestCase):
    async def test_expired_unlock_never_reaches_the_serial_writer(self):
        backend = SerialTransport("unused", 115200)
        backend.online = True
        backend.serial = Mock()
        with self.assertRaisesRegex(ValueError, "过期"):
            await backend._send(b"expired", deadline=time.monotonic() - 1)
        backend.serial.write.assert_not_called()
        await backend.close()

    async def test_trigger_wire_negotiation_and_busy_queue_expiration(self):
        backend = SerialTransport("no-hardware", 115200)
        backend.online = True
        messages = []

        async def ack(data, *, deadline=None):
            self.assertIsNotNone(deadline)
            frame = wire.parse_frame(wire.CobsDecoder().feed(data)[0])
            messages.append((frame.command, frame.payload))
            backend._reply(wire.Frame(2, wire.CMD_ACK, frame.sequence, bytes([frame.command, 0])))

        backend._send = ack
        with self.assertRaises(ValueError):
            await backend.trigger(1, deadline=time.monotonic() + 1)
        backend.features = wire.FEATURE_TRIGGER
        async with backend.command_lock:
            task = asyncio.create_task(backend.trigger(1, deadline=time.monotonic() + 0.001))
            await asyncio.sleep(0.01)
        with self.assertRaisesRegex(ValueError, "过期"):
            await task
        self.assertEqual(messages, [])
        self.assertEqual(await backend.trigger(1, deadline=time.monotonic() + 1), 2)
        self.assertEqual(messages, [(25, b"\x01\x02\x00\x00\x00")])
        self.assertEqual(backend.pending, {})
        backend.trigger_sequence = 0xFFFFFFFF
        with self.assertRaises(ValueError):
            await backend.trigger(1, deadline=time.monotonic() + 1)
        await backend.close()

    async def test_config_defaults_and_target_profile(self):
        self.assertFalse(Settings().trigger_enabled)
        for invalid in ({"trigger_enabled": "yes"}, {"trigger_actions": {"01": "bad"}},
                        {"trigger_actions": {"256": "bad"}}, {"trigger_actions": {}},
                        {"trigger_actions": {1: "bad"}}, {"trigger_actions": {"1": "\n"}},
                        {"local_socket": "/run/test.sock"},
                        {"mode": "edge", "local_socket": "test.sock"},
                        {"mode": "edge", "local_socket": "/test", "demo": True},
                        {"mode": "edge", "local_socket": "/test", "serial_port": "COM1"}):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                Settings(**invalid)
        with tempfile.TemporaryDirectory() as td:
            file = Path(td) / "test.toml"
            file.write_text('trigger_enabled=true\n[trigger_actions]\n1="Go"\n'
                            '[serial_target]\narch="EM_RISCV"\nram=[[0x1000,0x2000]]\nwake_cdc=false\n')
            settings = Settings.load(file)
            self.assertEqual(settings.trigger_actions, {"1": "Go"})
            self.assertTrue(settings.trigger_enabled)
            self.assertEqual(settings.serial_target.arch, "EM_RISCV")
            self.assertFalse(settings.serial_target.wake_cdc)
            self.assertTrue(RT1064.wake_cdc)
            with patch("smartcar_debug.serial_device.serial.Serial"), patch.object(wire, "wake_cdc_port") as wake:
                SerialTransport("unused", 115200, target=settings.serial_target)._open()
                wake.assert_not_called()
                SerialTransport("unused", 115200)._open()
                wake.assert_called_once()
            self.assertTrue(settings.serial_target.allows(0x1ffc, 4))
            self.assertFalse(settings.serial_target.allows(0x2000, 1))
            self.assertFalse(RT1064.allows(0x1ffc, 4))
            build = bytes(range(16))
            raw = build + b"\x01" + struct.pack("<IBI", 0x1000, 4, 5)
            with self.assertRaises(wire.ProtocolError):
                wire.parse_param_list(raw, build.hex())
            self.assertEqual(wire.parse_param_list(raw, build.hex(), target=settings.serial_target),
                             {4096: b"\x05\x00\x00\x00"})
        for ram in ([], [[0, 4]], [[1, 9], [4, 10]], [[1, 1 << 33]], [[True, 10]]):
            with self.assertRaises(ValueError):
                SerialTarget.from_config(dict(arch="EM_ARM", ram=ram))


if __name__ == "__main__":
    unittest.main()
