"""Regressions for the second API-contract audit (F2 remote scheme routing, F7).

Only Host behaviour is exercised: ``TestClient`` with temporary data
directories, demo devices and an in-process remote backend.  No real serial
port, Edge or Orange Pi is contacted.
"""

from __future__ import annotations

import copy
import itertools
import sys
import tempfile
import unittest
import warnings
from pathlib import Path

warnings.filterwarnings("ignore", message=r"Using `httpx` with `starlette\.testclient` is deprecated.*")
from fastapi.testclient import TestClient  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "gateway") not in sys.path:
    sys.path.insert(0, str(ROOT / "gateway"))

from smartcar_debug.app import create_app  # noqa: E402
from smartcar_debug.remote import RemoteTransport  # noqa: E402
from smartcar_debug.settings import Settings  # noqa: E402

EDGE_KEY = "edge-a"
EDGE_DEVICE = "edge-device-1"
EDGE_SESSION = "remote-session"
EDGE_BUILD = "b" * 32


def create_gateway(testcase):
    temp = tempfile.TemporaryDirectory()
    testcase.addCleanup(temp.cleanup)
    data_dir = Path(temp.name) / "host"
    app = create_app(Settings(mode="host", data_dir=data_dir, demo=True))
    client = TestClient(app, raise_server_exceptions=False)
    client.__enter__()
    testcase.addCleanup(client.__exit__, None, None, None)
    return app, client


class RecordingRemote(RemoteTransport):
    """In-process remote backend: records calls and returns canned answers."""

    def __init__(self):
        super().__init__("http://127.0.0.1:9", "远端车", "edge-test", "", "")
        self.answers = {"POST workspace": {"type": "snapshot"}}
        self.calls = []
        self.refreshes = 0
        self.remote = {"device_id": EDGE_DEVICE, "param_flash": True}
        self.session = EDGE_SESSION
        self.build_id = EDGE_BUILD
        self.protocol = 2
        self.slots = 8
        self.min_period = 2
        self.generation = 2
        self.index = None
        self.online = True
        self.snapshot = {
            "revision": 3,
            "schemes": {"远端方案": {"name": "远端方案"}},
            "active_scheme": "远端方案",
            "watch": {},
            "plots": {},
            "favorites": {},
            "groups_revision": 4,
            "device_schemes": {
                EDGE_DEVICE: {
                    "names": ["远端方案"],
                    "active": "远端方案",
                    "active_id": "sch_remote",
                    "watch": {},
                    "groups": [],
                    "groups_revision": 4,
                    "build_id": EDGE_BUILD,
                    "vofa": {},
                    "unmatched": {"variables": [], "log_sites": []},
                }
            },
            "devices": [],
            "recording": {},
        }

    async def request(self, method, route, **kwargs):
        self.calls.append((method, route, copy.deepcopy(kwargs)))
        return copy.deepcopy(self.answers.get(f"{method} {route}", {}))

    async def refresh(self):
        self.refreshes += 1


class ApiContractCase(unittest.TestCase):
    def setUp(self):
        self.app, self.client = create_gateway(self)
        self.bench = self.app.state.bench
        self.local_id = "demo-a"
        self.local_session = self.bench.devices[self.local_id].backend.session
        self._counter = itertools.count(1)

    def snapshot(self):
        response = self.client.get("/api/v1/workspace")
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def change_raw(self, **command):
        """Post a workspace command without adding device_id/session_id."""

        snapshot = self.snapshot()
        body = {
            "request_id": f"contract-{next(self._counter)}",
            "client_id": "api-contract-tests",
            "base_revision": snapshot["revision"],
        }
        body.update(command)
        return self.client.post("/api/v1/workspace", json=body)

    def local_change(self, **command):
        return self.change_raw(device_id=self.local_id,
                               session_id=self.local_session, **command)

    def select(self, device_id):
        snapshot = self.snapshot()
        response = self.client.post("/api/v1/workspace", json={
            "request_id": f"contract-{next(self._counter)}",
            "client_id": "api-contract-tests",
            "base_revision": snapshot["revision"],
            "action": "select",
            "device_id": device_id,
        })
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()


class RemoteSchemeRoutingTests(ApiContractCase):
    """F2: scheme_* defaults to the selected Edge when device_id is omitted."""

    def setUp(self):
        super().setUp()
        self.remote = RecordingRemote()
        self.bench.add_device(EDGE_KEY, "远端车", self.remote)
        self.select(EDGE_KEY)
        self.remote.calls.clear()

    def test_omitted_device_id_routes_all_scheme_actions_to_selected_edge(self):
        commands = [
            {"action": "scheme_create", "name": "远端方案"},
            {"action": "scheme_save", "name": "远端方案"},
            {"action": "scheme_copy", "name": "远端副本", "source": "远端方案"},
            {"action": "scheme_load", "name": "远端方案"},
            {"action": "scheme_rename", "name": "远端改名", "scheme_id": "sch_remote"},
            {"action": "scheme_delete", "name": "远端方案"},
        ]
        for command in commands:
            with self.subTest(action=command["action"]):
                before = len(self.remote.calls)
                response = self.change_raw(edge_revision=3, session_id=EDGE_SESSION,
                                           **command)
                self.assertEqual(response.status_code, 200, response.text)
                body = response.json()
                self.assertEqual(body["type"], "snapshot")
                # Host local workspace was not mutated by any remote action.
                self.assertEqual(body["schemes"], {})
                self.assertIsNone(body["active_scheme"])
                self.assertEqual(body["device_schemes"][EDGE_KEY]["names"],
                                 ["远端方案"])
                posts = [call for call in self.remote.calls[before:]
                         if call[:2] == ("POST", "workspace")]
                self.assertEqual(len(posts), 1)
                sent = posts[0][2]["json"]
                self.assertEqual(sent["action"], command["action"])
                self.assertEqual(sent["device_id"], EDGE_DEVICE)
                self.assertEqual(sent["session_id"], EDGE_SESSION)
                self.assertEqual(sent["base_revision"], 3)

        fresh = self.snapshot()
        self.assertEqual(fresh["schemes"], {})
        self.assertIsNone(fresh["active_scheme"])
        self.assertEqual(self.remote.refreshes, len(commands))

    def test_omitted_device_id_and_session_defaults_to_selected_edge_session(self):
        response = self.change_raw(action="scheme_load", name="远端方案",
                                   edge_revision=3)
        self.assertEqual(response.status_code, 200, response.text)
        posts = [call for call in self.remote.calls
                 if call[:2] == ("POST", "workspace")]
        self.assertEqual(len(posts), 1)
        sent = posts[0][2]["json"]
        self.assertEqual(sent["action"], "scheme_load")
        self.assertEqual(sent["device_id"], EDGE_DEVICE)
        self.assertEqual(sent["session_id"], EDGE_SESSION)
        fresh = self.snapshot()
        self.assertEqual(fresh["schemes"], {})
        self.assertIsNone(fresh["active_scheme"])

    def test_omitted_device_id_with_stale_session_is_rejected_without_local_write(self):
        response = self.change_raw(action="scheme_create", name="本地误写",
                                   session_id="stale-session", edge_revision=3)
        self.assertEqual(response.status_code, 409, response.text)
        self.assertIn("车辆会话或目标已切换", response.text)
        self.assertEqual(self.remote.calls, [])
        fresh = self.snapshot()
        self.assertEqual(fresh["schemes"], {})
        self.assertIsNone(fresh["active_scheme"])

    def test_explicit_device_id_keeps_existing_remote_and_local_semantics(self):
        # Explicit remote device still proxies to the Edge.
        proxied = self.change_raw(action="scheme_create", name="显式远端",
                                  device_id=EDGE_KEY, session_id=EDGE_SESSION,
                                  edge_revision=3)
        self.assertEqual(proxied.status_code, 200, proxied.text)
        self.assertEqual(proxied.json()["schemes"], {})
        self.assertEqual(len([call for call in self.remote.calls
                              if call[:2] == ("POST", "workspace")]), 1)

        # Explicit remote device still requires a matching session.
        before = len(self.remote.calls)
        rejected = self.change_raw(action="scheme_create", name="缺会话",
                                   device_id=EDGE_KEY, edge_revision=3)
        self.assertEqual(rejected.status_code, 409, rejected.text)
        self.assertIn("车辆会话或目标已切换", rejected.text)
        self.assertEqual(len(self.remote.calls), before)

        # Explicit local device while a remote device is selected stays local.
        local = self.change_raw(action="scheme_create", name="显式本地",
                                device_id=self.local_id,
                                session_id=self.local_session)
        self.assertEqual(local.status_code, 200, local.text)
        self.assertIn("显式本地", local.json()["schemes"])
        self.assertEqual(len(self.remote.calls), before)

    def test_local_selected_scheme_without_device_id_still_runs_locally(self):
        self.select(self.local_id)
        self.remote.calls.clear()
        created = self.change_raw(action="scheme_create", name="本地方案")
        self.assertEqual(created.status_code, 200, created.text)
        self.assertIn("本地方案", created.json()["schemes"])
        self.assertIsNone(created.json()["active_scheme"])

        loaded = self.change_raw(action="scheme_load", name="本地方案")
        self.assertEqual(loaded.status_code, 200, loaded.text)
        self.assertEqual(loaded.json()["active_scheme"], "本地方案")
        self.assertTrue(self.remote.calls == [],
                        "selected 本地设备时 scheme_* 不应调用远端")


class ActiveSchemeNullTests(ApiContractCase):
    """F7: deleting the active scheme keeps the active_scheme key as null."""

    def test_delete_active_scheme_sets_active_scheme_to_null(self):
        self.assertEqual(self.local_change(action="scheme_create", name="A").status_code, 200)
        loaded = self.local_change(action="scheme_load", name="A")
        self.assertEqual(loaded.status_code, 200, loaded.text)
        self.assertEqual(loaded.json()["active_scheme"], "A")

        deleted = self.local_change(action="scheme_delete", name="A")
        self.assertEqual(deleted.status_code, 200, deleted.text)
        body = deleted.json()
        self.assertIn("active_scheme", body)
        self.assertIsNone(body["active_scheme"])
        self.assertNotIn("A", body["schemes"])
        for info in body["device_schemes"].values():
            self.assertIsNone(info["active"])

        fresh = self.snapshot()
        self.assertIn("active_scheme", fresh)
        self.assertIsNone(fresh["active_scheme"])
        self.assertIsNone(fresh.get("active_scheme"))

        self.assertIn("active_scheme", self.bench.config)
        self.assertIsNone(self.bench.config["active_scheme"])

        # Legacy top-level fields stay present for old clients.
        for field in ("type", "instance_id", "workspace_id", "revision", "selected",
                      "active_scheme", "schemes", "watch", "plots", "favorites",
                      "vofa", "device_schemes", "devices", "recording", "managed"):
            self.assertIn(field, body)

    def test_delete_non_active_keeps_active_and_null_state_can_activate_again(self):
        self.assertEqual(self.local_change(action="scheme_create", name="A").status_code, 200)
        self.assertEqual(self.local_change(action="scheme_create", name="B").status_code, 200)
        self.assertEqual(self.local_change(action="scheme_load", name="A").status_code, 200)

        non_active = self.local_change(action="scheme_delete", name="B")
        self.assertEqual(non_active.status_code, 200, non_active.text)
        self.assertEqual(non_active.json()["active_scheme"], "A")

        deleted = self.local_change(action="scheme_delete", name="A")
        self.assertEqual(deleted.status_code, 200, deleted.text)
        self.assertIn("active_scheme", deleted.json())
        self.assertIsNone(deleted.json()["active_scheme"])

        self.assertEqual(self.local_change(action="scheme_create", name="C").status_code, 200)
        loaded = self.local_change(action="scheme_load", name="C")
        self.assertEqual(loaded.status_code, 200, loaded.text)
        self.assertEqual(loaded.json()["active_scheme"], "C")


if __name__ == "__main__":
    unittest.main()
