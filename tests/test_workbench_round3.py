"""Round-3 workbench/app regressions.

* An explicit, unknown ``device_id`` on ``scheme_*`` must never fall through to
  a Host-local scheme mutation (whether the selected device is local or a
  remote Edge), and must not call the Edge.  A known local ``device_id`` while
  a remote Edge is selected keeps its existing local semantics.
* ``GET /api/v1/history/segments`` accepts ``from_ms/to_ms/from_us/to_us`` and
  forwards/validates them; Edge 404/422 business statuses stay 404/422.

Only ``TestClient`` + temporary data dirs / in-process fakes are used; no real
serial port, Edge, MCU/Flash or vehicle is touched.
"""

from __future__ import annotations

import copy
import itertools
from pathlib import Path
import sys
import tempfile
import unittest
import warnings

warnings.filterwarnings("ignore", message=r"Using `httpx` with `starlette\.testclient` is deprecated.*")
from fastapi.testclient import TestClient  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "gateway") not in sys.path:
    sys.path.insert(0, str(ROOT / "gateway"))

from smartcar_debug.app import create_app  # noqa: E402
from smartcar_debug.remote import RemoteHTTPError, RemoteTransport  # noqa: E402
from smartcar_debug.settings import Settings  # noqa: E402

EDGE_KEY = "edge-a"
EDGE_DEVICE = "edge-device-1"
EDGE_SESSION = "remote-session"
EDGE_BUILD = "b" * 32


class RecordingRemote(RemoteTransport):
    """In-process remote backend for Host routing tests (never opens a socket)."""

    def __init__(self):
        super().__init__("http://127.0.0.1:9", "远端车", "edge-test", "", "")
        # Keep history_remote on its backend.request() path (no real HTTP).
        self.http = None
        self.calls = []
        self.refreshes = 0
        self.error = None
        self.remote = {"device_id": EDGE_DEVICE, "param_flash": True}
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
        self.online = True
        self.session = EDGE_SESSION
        self.build_id = EDGE_BUILD
        self.protocol = 2
        self.slots = 8
        self.min_period = 2
        self.generation = 2
        self.index = None

    async def request(self, method, route, **kwargs):
        self.calls.append((method, route, copy.deepcopy(kwargs)))
        if self.error is not None:
            raise self.error
        if route == "history/segments":
            return {"segments": [], "total": 0, "page": 1, "page_size": 100}
        if route == "workspace":
            return {"type": "snapshot"}
        return {}

    async def refresh(self):
        self.refreshes += 1


SCHEME_COMMANDS = [
    ("scheme_create", {"name": "未知设备误建"}),
    ("scheme_save", {"name": "未知设备误存"}),
    ("scheme_copy", {"name": "未知设备误复制", "source": "远端方案"}),
    ("scheme_load", {"name": "远端方案"}),
    ("scheme_rename", {"name": "未知设备误改名", "scheme_id": "sch_remote"}),
    ("scheme_delete", {"name": "远端方案"}),
]


class WorkbenchRound3Case(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="smartcar-wb3-")
        self.addCleanup(temp.cleanup)
        self.app = create_app(Settings(mode="host", data_dir=Path(temp.name) / "host",
                                       demo=True))
        self.client = TestClient(self.app, raise_server_exceptions=False)
        self.client.__enter__()
        self.addCleanup(self.client.__exit__, None, None, None)
        self.bench = self.app.state.bench
        self.local_id = "demo-a"
        self.local_session = self.bench.devices[self.local_id].backend.session
        self._counter = itertools.count(1)

    def snapshot(self):
        response = self.client.get("/api/v1/workspace")
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def change(self, **command):
        body = {
            "request_id": f"wb3-{next(self._counter)}",
            "client_id": "workbench-round3-tests",
            "base_revision": self.snapshot()["revision"],
        }
        body.update(command)
        return self.client.post("/api/v1/workspace", json=body)

    def add_remote(self):
        remote = RecordingRemote()
        self.bench.add_device(EDGE_KEY, "远端车", remote)
        return remote

    def select(self, device_id):
        response = self.change(action="select", device_id=device_id)
        self.assertEqual(response.status_code, 200, response.text)


class ExplicitUnknownDeviceSchemeTests(WorkbenchRound3Case):
    def test_unknown_explicit_device_rejected_when_local_selected(self):
        before = self.snapshot()
        self.assertEqual(before["selected"], self.local_id)
        for action, fields in SCHEME_COMMANDS:
            with self.subTest(action=action):
                response = self.change(action=action, device_id="ghost-device",
                                       session_id="not-a-session", **fields)
                self.assertEqual(response.status_code, 422, response.text)
                self.assertIn("找不到设备", response.text)
                after = self.snapshot()
                self.assertEqual(after["schemes"], before["schemes"], action)
                self.assertEqual(after["revision"], before["revision"], action)
                self.assertEqual(after["groups_revision"], before["groups_revision"], action)
                self.assertEqual(after["active_scheme"], before["active_scheme"], action)

    def test_unknown_explicit_device_rejected_when_remote_selected(self):
        remote = self.add_remote()
        self.select(EDGE_KEY)
        remote.calls.clear()
        remote.refreshes = 0
        before = self.snapshot()
        self.assertEqual(before["selected"], EDGE_KEY)
        self.assertEqual(before["schemes"], {})

        for action, fields in SCHEME_COMMANDS:
            with self.subTest(action=action):
                # Explicit unknown target with the remote session/revision: it
                # must be rejected, not silently routed to the selected Edge
                # and not fall through to a Host-local mutation.
                response = self.change(action=action, device_id="ghost-device",
                                       session_id=EDGE_SESSION, edge_revision=3,
                                       **fields)
                self.assertEqual(response.status_code, 422, response.text)
                self.assertIn("找不到设备", response.text)
                self.assertEqual(remote.calls, [], action)
                self.assertEqual(remote.refreshes, 0, action)
                after = self.snapshot()
                self.assertEqual(after["schemes"], before["schemes"], action)
                self.assertEqual(after["revision"], before["revision"], action)
                self.assertEqual(after["groups_revision"], before["groups_revision"], action)
                self.assertIsNone(after.get("active_scheme"), action)
                self.assertEqual(after["selected"], EDGE_KEY, action)

        # Existing F2 contract: an explicit *known local* device while a remote
        # Edge is selected still stays local and does not call the Edge.
        local = self.change(action="scheme_create", name="显式本地",
                            device_id=self.local_id, session_id=self.local_session)
        self.assertEqual(local.status_code, 200, local.text)
        self.assertIn("显式本地", local.json()["schemes"])
        self.assertEqual(remote.calls, [])
        self.assertEqual(remote.refreshes, 0)


class HistorySegmentsRound3Tests(WorkbenchRound3Case):
    def test_segments_time_window_validated_locally(self):
        ok = self.client.get("/api/v1/history/segments", params={
            "from_ms": 1000, "to_ms": 2000,
            "from_us": 1_000_000, "to_us": 2_000_000})
        self.assertEqual(ok.status_code, 200, ok.text)
        self.assertIn("segments", ok.json())

        bad_ms = self.client.get("/api/v1/history/segments", params={
            "from_ms": 2000, "to_ms": 1000})
        self.assertEqual(bad_ms.status_code, 422, bad_ms.text)
        self.assertIn("from_ms", bad_ms.json()["detail"])

        bad_us = self.client.get("/api/v1/history/segments", params={
            "from_us": 2_000_000, "to_us": 1_000_000})
        self.assertEqual(bad_us.status_code, 422, bad_us.text)
        self.assertIn("from_us", bad_us.json()["detail"])

    def test_segments_time_window_forwarded_and_edge_status_preserved(self):
        remote = self.add_remote()
        self.select(EDGE_KEY)
        remote.calls.clear()
        response = self.client.get("/api/v1/history/segments", params={
            "device_id": EDGE_KEY, "from_ms": 1000, "to_ms": 2000,
            "from_us": 3_000_000, "to_us": 4_000_000,
            "session_id": "sess-1", "page": 2, "page_size": 25})
        self.assertEqual(response.status_code, 200, response.text)
        calls = [call for call in remote.calls
                 if call[0] == "GET" and call[1] == "history/segments"]
        self.assertEqual(len(calls), 1)
        forwarded = calls[0][2]["params"]
        self.assertEqual(forwarded["device_id"], EDGE_DEVICE)
        self.assertEqual(forwarded["session_id"], "sess-1")
        self.assertEqual(forwarded["from_ms"], 1000)
        self.assertEqual(forwarded["to_ms"], 2000)
        self.assertEqual(forwarded["from_us"], 3_000_000)
        self.assertEqual(forwarded["to_us"], 4_000_000)
        self.assertEqual(forwarded["page"], 2)
        self.assertEqual(forwarded["page_size"], 25)

        # Edge 422 / 404 business statuses survive the Host proxy.
        remote.error = RemoteHTTPError(422, "from_ms 不能大于 to_ms")
        bad = self.client.get("/api/v1/history/segments", params={
            "device_id": EDGE_KEY, "from_ms": 20, "to_ms": 10})
        self.assertEqual(bad.status_code, 422, bad.text)
        self.assertIn("from_ms", bad.json()["detail"])

        remote.error = RemoteHTTPError(404, "找不到录制会话")
        missing = self.client.get("/api/v1/history/segments", params={
            "device_id": EDGE_KEY, "session_id": "0" * 32})
        self.assertEqual(missing.status_code, 404, missing.text)
        self.assertIn("找不到录制会话", missing.json()["detail"])


if __name__ == "__main__":
    unittest.main()
