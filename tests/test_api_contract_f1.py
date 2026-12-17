"""F1 regression: Host preserves a remote Edge workspace 409.

Contract under test:

* ``RemoteTransport.request()`` raises ``RemoteHTTPError(ValueError)`` for
  every non-2xx Edge answer and exposes ``status`` / ``detail``.
* Host ``POST /api/v1/workspace`` maps a proxied Edge 409 back to Host 409
  with the Edge ``detail`` and a fresh Host ``snapshot`` (so the client can
  recompute both ``base_revision`` and ``edge_revision`` and retry).
* Every other remote status keeps the previous workspace mapping: non-409
  remote HTTP errors stay 422, local conflicts stay 409+snapshot, and a
  plain ``ValueError`` stays 422.  Existing ``except ValueError`` callers
  (poll loop, reconnect/demand/scheme proxies) still catch the new error.

Only ``TestClient`` and in-process stubs are used: no serial port, real Edge
or Host socket is contacted.
"""

from __future__ import annotations

import asyncio
import copy
import itertools
import sys
import tempfile
import time
import unittest
import warnings
from pathlib import Path

import httpx

warnings.filterwarnings("ignore", message=r"Using `httpx` with `starlette\.testclient` is deprecated.*")
from fastapi.testclient import TestClient  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "gateway") not in sys.path:
    sys.path.insert(0, str(ROOT / "gateway"))

from smartcar_debug.app import create_app  # noqa: E402
from smartcar_debug.remote import RemoteHTTPError, RemoteTransport  # noqa: E402
from smartcar_debug.settings import Settings  # noqa: E402


class RecordingHTTP:
    """Minimal async HTTP client double returning one canned httpx response."""

    def __init__(self, response):
        self.response = response
        self.calls = []

    async def request(self, method, route, **kwargs):
        self.calls.append((method, route, kwargs))
        return self.response


class RemoteHTTPErrorTests(unittest.TestCase):
    """``RemoteTransport.request()`` must not lose the remote HTTP status."""

    def _run(self, scenario):
        """Run one async scenario against a fresh transport and real loop."""

        async def run():
            transport = RemoteTransport("http://edge.test", "远端车", "edge-f1", "", "")
            original = transport.http
            try:
                return await scenario(transport)
            finally:
                await original.aclose()
                http = transport.http
                if http is not original and hasattr(http, "aclose"):
                    await http.aclose()
        return asyncio.run(run())

    def request_error(self, response, method="POST", route="workspace", **kwargs):
        async def scenario(transport):
            transport.http = RecordingHTTP(response)
            with self.assertRaises(RemoteHTTPError) as caught:
                await transport.request(method, route, **kwargs)
            return caught.exception
        return self._run(scenario)

    def request_ok(self, response, method="GET", route="workspace"):
        async def scenario(transport):
            transport.http = RecordingHTTP(response)
            return await transport.request(method, route)
        return self._run(scenario)

    def test_error_exposes_status_and_detail_and_stays_a_value_error(self):
        error = RemoteHTTPError(409, "车端方案版本已更新")
        self.assertIsInstance(error, ValueError)
        self.assertEqual(error.status, 409)
        self.assertEqual(error.detail, "车端方案版本已更新")
        self.assertEqual(str(error), "车端方案版本已更新")
        fallback = RemoteHTTPError(503)
        self.assertEqual(fallback.status, 503)
        self.assertIsNone(fallback.detail)
        self.assertEqual(str(fallback), "Edge HTTP 503")
        self.assertEqual(RemoteHTTPError("409", "x").status, 409)

    def test_non_2xx_json_detail_raises_remote_http_error(self):
        error = self.request_error(httpx.Response(409, json={"detail": "车端方案版本已更新"}),
                                   json={"action": "groups_apply"})
        self.assertIsInstance(error, ValueError)
        self.assertEqual(error.status, 409)
        self.assertEqual(error.detail, "车端方案版本已更新")
        self.assertEqual(str(error), "车端方案版本已更新")

    def test_remote_http_error_is_catchable_as_plain_value_error(self):
        async def scenario(transport):
            transport.http = RecordingHTTP(httpx.Response(409, json={"detail": "车端方案版本已更新"}))
            with self.assertRaises(ValueError) as caught:
                await transport.request("POST", "workspace", json={})
            return caught.exception
        error = self._run(scenario)
        self.assertIsInstance(error, RemoteHTTPError)
        self.assertEqual(error.status, 409)

    def test_non_json_error_keeps_edge_http_fallback_message(self):
        error = self.request_error(httpx.Response(503, text="upstream busy"), "GET", "workspace")
        self.assertEqual(error.status, 503)
        self.assertIsNone(error.detail)
        self.assertEqual(str(error), "Edge HTTP 503")

    def test_json_error_without_detail_uses_edge_http_fallback(self):
        error = self.request_error(httpx.Response(422, json={"error": "validation failed"}))
        self.assertEqual(error.status, 422)
        self.assertIsNone(error.detail)
        self.assertEqual(str(error), "Edge HTTP 422")

    def test_structured_detail_is_kept_verbatim(self):
        detail = [{"loc": ["body", "action"], "msg": "field required"}]
        error = self.request_error(httpx.Response(422, json={"detail": detail}))
        self.assertEqual(error.status, 422)
        self.assertEqual(error.detail, detail)
        self.assertIn("field required", str(error))

    def test_success_response_returns_json(self):
        result = self.request_ok(httpx.Response(200, json={"type": "snapshot", "revision": 3}))
        self.assertEqual(result, {"type": "snapshot", "revision": 3})

    def test_poll_loop_still_catches_remote_http_error(self):
        """The remote poll loop only catches ValueError; the subclass must fit."""

        async def scenario(transport):
            transport.http = RecordingHTTP(httpx.Response(409, json={"detail": "车端方案版本已更新"}))
            transport.online = True
            task = asyncio.create_task(transport._poll())
            try:
                deadline = time.monotonic() + 3.0
                while transport.online and time.monotonic() < deadline:
                    await asyncio.sleep(0.02)
                self.assertFalse(transport.online)
                self.assertIsNone(transport.connection)
            finally:
                transport.closed = True
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        self._run(scenario)


class StubRemote(RemoteTransport):
    """In-process remote transport: no socket, canned snapshot, shared error."""

    def __init__(self):
        super().__init__("http://127.0.0.1:9", "远端车", "edge-f1", "", "")
        self.error = None
        self.remote = {"device_id": "mcu-remote-1", "param_flash": True}
        self.snapshot = {"revision": 3, "schemes": {}, "active_scheme": None, "watch": {},
                         "device_schemes": {}, "devices": [], "recording": {},
                         "groups_revision": 0}
        self.online = True
        self.session = "remote-session"
        self.build_id = "b" * 32
        self.protocol = 2
        self.slots = 8
        self.min_period = 2
        self.generation = 2
        self.index = None
        self.refreshes = 0
        self.calls = []

    async def request(self, method, route, **kwargs):
        self.calls.append((method, route, copy.deepcopy(kwargs)))
        if self.error is not None:
            raise self.error
        return {}

    async def refresh(self):
        self.refreshes += 1


class WorkspaceRemoteMappingTests(unittest.TestCase):
    """Host workspace proxy contract for remote Edge errors."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        app = create_app(Settings(mode="host", data_dir=Path(temp.name) / "host",
                                  demo=False, pairing={}, edge_id=""))
        self.client = TestClient(app, raise_server_exceptions=False)
        self.client.__enter__()
        self.addCleanup(self.client.__exit__, None, None, None)
        self.bench = app.state.bench
        self.remote = StubRemote()
        self.bench.add_device("edge-f1", "远端车", self.remote)
        response = self.client.get("/api/v1/workspace")
        self.assertEqual(response.status_code, 200, response.text)
        self.snapshot = response.json()
        self.edge_revision = self.snapshot["devices"][0]["edge_revision"]
        self.assertEqual(self.edge_revision, 3)
        self.counter = itertools.count(1)

    def change(self, **overrides):
        body = dict(
            request_id=f"f1-{next(self.counter)}",
            client_id="f1-tests",
            base_revision=self.snapshot["revision"],
            edge_revision=self.edge_revision,
            device_id="edge-f1",
            session_id=self.remote.session,
            action="groups_apply",
        )
        body.update(overrides)
        return self.client.post("/api/v1/workspace", json=body)

    def assert_workspace_snapshot(self, body):
        snapshot = body.get("snapshot")
        self.assertIsInstance(snapshot, dict, body)
        self.assertEqual(snapshot.get("type"), "snapshot")
        self.assertEqual(snapshot.get("instance_id"), self.snapshot["instance_id"])
        self.assertEqual(snapshot.get("revision"), self.snapshot["revision"])
        device = next((row for row in snapshot.get("devices", [])
                       if row.get("device_id") == "edge-f1"), None)
        self.assertIsNotNone(device, snapshot)
        self.assertEqual(device.get("session_id"), "remote-session")
        self.assertEqual(device.get("edge_revision"), self.edge_revision)

    def test_remote_workspace_409_returns_409_with_detail_and_snapshot(self):
        self.remote.error = RemoteHTTPError(409, "车端方案版本已更新")
        response = self.change()
        self.assertEqual(response.status_code, 409, response.text)
        body = response.json()
        self.assertEqual(body["detail"], "车端方案版本已更新")
        self.assert_workspace_snapshot(body)

        # The Host forwarded the Edge command with Edge-side ids and revision.
        self.assertEqual(len(self.remote.calls), 1)
        method, route, kwargs = self.remote.calls[0]
        self.assertEqual((method, route), ("POST", "workspace"))
        sent = kwargs["json"]
        self.assertEqual(sent["device_id"], "mcu-remote-1")
        self.assertEqual(sent["session_id"], "remote-session")
        self.assertEqual(sent["base_revision"], self.edge_revision)

        # A follow-up GET is still the normal fresh snapshot path.
        fresh = self.client.get("/api/v1/workspace")
        self.assertEqual(fresh.status_code, 200, fresh.text)
        self.assertEqual(fresh.json()["revision"], self.snapshot["revision"])

    def test_remote_workspace_409_without_detail_uses_edge_http_fallback(self):
        self.remote.error = RemoteHTTPError(409)
        response = self.change()
        self.assertEqual(response.status_code, 409, response.text)
        body = response.json()
        self.assertEqual(body["detail"], "Edge HTTP 409")
        self.assert_workspace_snapshot(body)

    def test_remote_workspace_non_409_keeps_existing_422_mapping(self):
        cases = [
            (404, "找不到车端资源", "找不到车端资源"),
            (422, "车端参数无效", "车端参数无效"),
            (500, None, "Edge HTTP 500"),
            (502, None, "Edge HTTP 502"),
            (503, None, "Edge HTTP 503"),
        ]
        for status, detail, expected in cases:
            with self.subTest(status=status):
                self.remote.error = RemoteHTTPError(status, detail)
                response = self.change()
                self.assertEqual(response.status_code, 422, response.text)
                body = response.json()
                self.assertEqual(body["detail"], expected)
                self.assertNotIn("snapshot", body)

    def test_local_workspace_conflicts_still_return_409_with_snapshot(self):
        # The remote 503 would leak as 422 if any local Conflict path was broken.
        self.remote.error = RemoteHTTPError(503, None)
        stale_host = self.change(base_revision=self.snapshot["revision"] - 1)
        self.assertEqual(stale_host.status_code, 409, stale_host.text)
        self.assert_workspace_snapshot(stale_host.json())
        stale_edge = self.change(edge_revision=self.edge_revision - 1)
        self.assertEqual(stale_edge.status_code, 409, stale_edge.text)
        self.assert_workspace_snapshot(stale_edge.json())
        self.assertEqual(self.remote.calls, [])

    def test_plain_value_error_in_workspace_still_returns_422(self):
        self.remote.error = ValueError("车辆离线")
        response = self.change()
        self.assertEqual(response.status_code, 422, response.text)
        body = response.json()
        self.assertEqual(body["detail"], "车辆离线")
        self.assertNotIn("snapshot", body)

    def test_existing_proxy_callers_still_catch_remote_http_error(self):
        self.remote.error = RemoteHTTPError(503)
        response = self.client.post("/api/v1/devices/edge-f1/reconnect", json={})
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(response.json()["detail"], "Edge HTTP 503")
        response = self.client.get("/api/v1/demand", params={"device_id": "edge-f1"})
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(response.json()["detail"], "Edge HTTP 503")

    def test_other_remote_conflicts_keep_409_without_workspace_snapshot(self):
        self.remote.error = RemoteHTTPError(409, "方案名已存在")
        response = self.client.post("/api/v1/schemes/import", json={
            "device_id": "edge-f1",
            "document": {"format": "smartcar-scheme", "version": 1,
                         "scheme": {"name": "远端"}},
        })
        self.assertEqual(response.status_code, 409, response.text)
        body = response.json()
        self.assertEqual(body["detail"], "方案名已存在")
        self.assertNotIn("snapshot", body)


if __name__ == "__main__":
    unittest.main()
