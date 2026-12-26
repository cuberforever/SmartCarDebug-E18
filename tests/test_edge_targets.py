"""One board, two independent devices, one paired Host. No serial hardware."""

import asyncio
from hashlib import sha256
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "gateway"))

from smartcar_debug.annotation_model import ModelSettings
from smartcar_debug.app import create_app
from smartcar_debug.edge_targets import LINUX_PATH, split_targets
from smartcar_debug.mock import MockTransport, demo_index
from smartcar_debug.remote import RemoteTransport
from smartcar_debug.settings import Settings

API = "/api/v1"
PAIR = "simulation-only"
EDGE = "https://127.0.0.1:19765"
JOIN = dict(endpoint=EDGE, edge_id="car", alias="训练车", token=PAIR)


async def mock_connection(bench):
    # Use the same build and variable keys to expose cross-target cache bugs.
    profile = "linux" if bench.settings.local_socket else "mcu"
    index = bench.store.insert(demo_index("same-image"), "demo")
    agent = MockTransport(index)
    agent.transport = "local_socket" if profile == "linux" else "usb_cdc"
    bench.add_device(profile, profile, agent, index)
    bench.set_managed("online")
    await asyncio.Event().wait()


class EdgeTargetsTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch("smartcar_debug.runtime.maintain_connection", mock_connection))

    def start_edge(self, display="linux"):
        self.cfg = Settings(mode="edge", edge_id="car", serial_port="mock", local_socket="/tmp/test.sock",
                            data_dir=self.root / "edge", two_devices=True, panel_target=display,
                            pairing={"pc": sha256(PAIR.encode()).hexdigest()}, retention_enabled=False)
        self.edge = create_app(self.cfg)
        self.board = self.enterContext(TestClient(self.edge, base_url="https://testserver"))
        for _ in range(80):
            if all(self.board.get(p + API + "/workspace").json()["devices"] for p in ("", LINUX_PATH)):
                return
            time.sleep(0.015)
        self.fail("mock connections not started")

    def start_host(self):
        cfg = Settings(data_dir=self.root / "pc", retention_enabled=False, annotation_ai=ModelSettings(
            enabled=True, model="simulation", base_url="http://127.0.0.1:1/v1"))
        self.host = create_app(cfg)
        # TestClient has no UDP peer. Keep the stub through Host shutdown:
        # the background health poll can renew either device after connect().
        # Paired Linux integration tests exercise the real UDP transport.
        self.enterContext(patch.object(RemoteTransport, "subscribe", return_value=None))
        self.pc = self.enterContext(TestClient(self.host))
        self.failed_target = False
        self.seen = []
        original_connect = RemoteTransport.connect

        async def http(request):
            self.seen.append(request.url.path)
            if self.failed_target and request.url.path.startswith(LINUX_PATH):
                return httpx.Response(503, json={"detail": "test target unavailable"})
            result = await asyncio.to_thread(
                self.board.request, request.method, request.url.raw_path.decode(),
                content=request.content, headers={k: v for k, v in request.headers.items()
                                                  if k in ("authorization", "content-type")})
            return httpx.Response(result.status_code, content=result.content,
                                  headers={"content-type": result.headers.get("content-type", "")})

        async def connect(backend):
            base_url = backend.http.base_url
            await backend.http.aclose()
            backend.http = httpx.AsyncClient(base_url=base_url, transport=httpx.MockTransport(http),
                                             headers={"Authorization": "Bearer " + backend.token})
            return await original_connect(backend)

        self.enterContext(patch.object(RemoteTransport, "connect", connect))
        answer = self.pc.post(API + "/edges", json=JOIN)
        self.assertEqual(answer.status_code, 200, answer.text)
        self.joined = answer.json()

    def test_one_listener_two_isolated_runtimes(self):
        self.start_edge()
        health = self.board.get(API + "/health").json()
        self.assertEqual([t["kind"] for t in health["targets"]], ["mcu", "linux"])
        self.assertEqual([t["panel"] for t in health["targets"]], [False, True])
        other = self.board.get(LINUX_PATH + API + "/health").json()
        self.assertEqual(other["edge_id"], "car-linux")
        self.assertNotIn("targets", other)
        self.assertNotEqual(health["instance_id"], other["instance_id"])
        self.assertEqual(self.board.get(LINUX_PATH + "/").status_code, 404)
        self.assertEqual(self.board.get(LINUX_PATH + API + "/triggers").status_code, 403)
        self.assertEqual(self.board.get(API + "/triggers").json()["device_id"], "linux")
        with self.board.websocket_connect(API + "/events?status_only=1") as ws:
            self.assertEqual(ws.receive_json()["selected"], "linux")
        self.assertEqual(self.board.get(API + "/workspace").json()["selected"], "mcu")
        self.assertEqual(self.board.get(LINUX_PATH + API + "/workspace").json()["selected"], "linux")
        mcu, linux, _ = split_targets(self.cfg)
        self.assertFalse(mcu.local_socket)
        self.assertFalse(linux.serial_port)
        self.assertNotEqual(mcu.data_dir, linux.data_dir)

    def test_mcu_operator_target_is_fixed_and_has_no_alternate_command_path(self):
        self.start_edge("mcu")
        self.assertEqual(self.board.get(API + "/triggers").json()["device_id"], "mcu")
        self.assertEqual(self.board.post(LINUX_PATH + API + "/triggers/arm", json={}).status_code, 403)
        with self.board.websocket_connect(API + "/events?status_only=1") as ws:
            self.assertEqual(ws.receive_json()["selected"], "mcu")
        for headers in ({"Authorization": "Bearer " + PAIR}, {"Forwarded": "for=127.0.0.1"}):
            self.assertFalse(self.board.get(API + "/triggers", headers=headers).json()["enabled"])

    def test_local_archive_does_not_cross_the_device_boundary(self):
        self.start_edge()
        with patch("smartcar_debug.app.HistorySync") as sync:
            sync.return_value.sync.return_value.to_dict.return_value = {"ok": True}
            for prefix, key in (("", "mcu"), (LINUX_PATH, "linux")):
                dest = self.root / ("archive-" + key)
                response = self.board.post(prefix + API + "/history/archive",
                                           json={"destination": str(dest), "device_id": key})
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(sync.call_args.args[0], "http://127.0.0.1:8765" + prefix)
                self.assertEqual(sync.call_args.kwargs["device_id"], key)

    def select(self, device_id):
        snapshot = self.pc.get(API + "/workspace").json()
        r = self.pc.post(API + "/workspace", json=dict(device_id=device_id, action="select", client_id="test",
                         base_revision=snapshot["revision"], request_id="test-" + str(snapshot["revision"])))
        self.assertEqual(r.status_code, 200, r.text)

    def test_join_once_select_each_device_and_protect_delayed_annotation(self):
        self.start_edge()
        self.start_host()
        ids = self.joined["connected_devices"]
        self.assertEqual(len(set(ids)), 2)
        self.assertEqual(ids[0], self.joined["connected_device"])
        self.assertEqual([d["source_transport"] for d in self.joined["devices"]], ["usb_cdc", "local_socket"])
        self.assertEqual(len(self.pc.get(API + "/edges").json()), 1)
        self.assertNotIn(PAIR, self.pc.get(API + "/edges").text)
        mcu, linux = self.joined["devices"]
        self.assertEqual(mcu["active_index"], linux["active_index"])
        idx = self.pc.get(API + "/indexes/" + mcu["active_index"]).json()
        key = idx["variables"][0]["key"]
        route = API + "/annotations/" + idx["build_id"] + "/" + key
        headers = {"X-SmartCar-Device": ids[0], "X-SmartCar-Session": mcu["session_id"],
                   "X-SmartCar-Instance": self.joined["instance_id"]}
        saved = self.pc.put(route, json={"display_name": "MCU速度", "expected_revision": 0}, headers=headers)
        self.assertEqual(saved.status_code, 200, saved.text)
        self.select(ids[1])
        for name in headers:
            check = dict(headers)
            check.update({"X-SmartCar-Device": ids[1], "X-SmartCar-Session": linux["session_id"]})
            check[name] = "stale"
            self.assertEqual(self.pc.get(route, headers=check).status_code, 409)
        self.assertEqual(self.pc.put(route, headers=headers, json={"display_name": "wrong"}).status_code, 409)
        self.assertEqual(self.pc.get(route).status_code, 404)

        async def model(client, fields):
            return [dict(fields=dict(display_name="Linux速度", description="", unit="", tags=[]), confidence=0.75)]
        self.host.state.annotation_jobs.model.generate = model
        ai = API + "/annotation-ai/jobs"
        request = dict(device_id=ids[1], session_id=linux["session_id"], build_id=idx["build_id"],
                       index_digest=idx["digest"], var_keys=[key])
        started = self.pc.post(ai, json=request)
        self.assertEqual(started.status_code, 200, started.text)
        url = ai + "/" + started.json()["job_id"]
        for _ in range(100):
            result = self.pc.get(url).json()
            if result["state"] != "running":
                break
            time.sleep(.01)
        self.assertEqual(result["saved"], 1, result)
        self.assertIn("Linux速度", self.pc.get(route).text)
        self.assertIn(LINUX_PATH + API + "/annotation-ai/edge", self.seen)
        self.select(ids[0])
        self.assertIn("MCU速度", self.pc.get(route).text)
        self.assertFalse(self.pc.get(url).json()["actionable"])
        self.assertEqual(self.pc.post(url + "/undo", json={}).status_code, 409)
        self.assertEqual(self.board.get(API + "/triggers").json()["device_id"], "linux")

    def test_offline_mcu_keeps_its_session_but_cannot_receive_an_index(self):
        self.start_edge()
        self.start_host()
        mcu, linux = self.joined["devices"]
        params = dict(device_id=mcu["device_id"], session_id=mcu["session_id"])
        remote = self.host.state.bench.devices[mcu["device_id"]].backend
        with patch.object(remote, "refresh", return_value=None):
            remote.online = False
            self.assertTrue(remote.session)
            self.assertEqual(remote.session, params["session_id"])
            for kind in ("import", "elf"):
                route = "/indexes/" + kind
                before = self.seen.count(API + route)
                response = self.pc.post(API + "/indexes/edge/" + kind, params=params, content=b"no-forward")
                self.assertEqual(response.status_code, 409, response.text)
                self.assertIn("离线", response.json()["detail"])
                self.assertEqual(self.seen.count(API + route), before)
        self.assertEqual(self.pc.get(API + "/workspace").json()["devices"][1]["active_index"], linux["active_index"])

    def test_upload_rechecks_remote_state_instead_of_trusting_last_poll(self):
        self.start_edge()
        self.start_host()
        mcu = self.joined["devices"][0]
        remote = self.host.state.bench.devices[mcu["device_id"]].backend
        agent = self.edge.state.bench.devices["mcu"].backend
        self.assertTrue(remote.online)
        with patch.object(remote, "refresh", return_value=None):
            agent.online = False
            self.assertTrue(remote.online)
            before = self.seen.count(API + "/indexes/import")
            response = self.pc.post(API + "/indexes/edge/import", json=demo_index("pending"),
                                    params=dict(device_id=mcu["device_id"], session_id=mcu["session_id"]))
            self.assertEqual(response.status_code, 409, response.text)
            self.assertEqual(self.seen.count(API + "/indexes/import"), before)

    def test_edge_refuses_late_mcu_uploads_with_stale_identity_without_changing_catalog(self):
        self.start_edge()
        snapshot = self.board.get(API + "/workspace").json()
        device = snapshot["devices"][0]
        guard = dict(device_id=device["device_id"], session_id=device["session_id"],
                     instance_id=snapshot["instance_id"])
        original = self.board.get(API + "/indexes").json()
        index = demo_index("pending")
        for stale in ({"device_id": "old"}, {"session_id": "old"}, {"instance_id": "old"}, {"session_id": ""}):
            for kind in ("import", "elf"):
                response = self.board.post(API + "/indexes/" + kind, params={**guard, **stale}, json=index)
                self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(self.board.get(API + "/indexes").json(), original)
        ok = self.board.post(API + "/indexes/import", params=guard, json=index)
        self.assertEqual(ok.status_code, 200, ok.text)
        self.assertEqual(ok.json()["digest"], index["digest"])

    def test_edge_rechecks_target_after_elf_parsing_before_insert(self):
        self.start_edge()
        unit = self.edge.state.bench.devices["mcu"]
        original = self.board.get(API + "/indexes").json()
        guard = dict(device_id=unit.key, session_id=unit.backend.session)

        def parse(_raw):
            unit.backend.online = False
            return demo_index("interrupted")

        with patch.object(self.edge.state.bench.store, "parse", side_effect=parse):
            response = self.board.post(API + "/indexes/elf", params=guard, content=b"fixture")
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(self.board.get(API + "/indexes").json(), original)

    def test_failed_second_handshake_preserves_the_previous_pair(self):
        self.start_edge()
        self.start_host()
        before = [u.backend for u in self.host.state.bench.devices.values()]
        self.failed_target = True
        failed = self.pc.post(API + "/edges", json=JOIN)
        self.assertNotEqual(failed.status_code, 200)
        self.assertEqual(before, [u.backend for u in self.host.state.bench.devices.values()])
        self.assertFalse(any(backend.closed for backend in before))

    def test_two_transports_must_be_opted_into(self):
        kwargs = dict(mode="edge", edge_id="car", serial_port="mock", local_socket="/tmp/mock.sock")
        with self.assertRaises(ValueError):
            Settings(**kwargs)
        for extra in ({"edge_id": ""}, {"serial_port": ""}, {"local_socket": ""}, {"demo": True},
                      {"panel_target": "remote"}, {"mode": "host"}):
            with self.assertRaises(ValueError):
                Settings(**dict(kwargs, two_devices=True, **extra))


if __name__ == "__main__":
    unittest.main()
