"""P0 regressions: demand merge view, Flash ledger, reconnect and VOFA+.

Uses ``TestClient`` with temporary data directories and demo/mock devices (plus
in-process remote stubs), so no real serial port, Edge or Host on port 8765 is
contacted.  The tests cover:

* ``GET /api/v1/demand`` merge sources (group/temporary/watch/plot/mcp) and
  requested/effective periods,
* ``GET /api/v1/flash`` confirmed records, ``verified_this_boot`` vs
  ``last_confirmed``, unknown/failed PERSIST never overwriting a record,
* ``POST /api/v1/devices/{id}/reconnect`` for Host, Edge, unknown devices,
  session mismatch, remote proxies and unreachable Edge error mapping,
* ``GET/POST /api/v1/vofa`` status, select/start/stop, validation and security.

All tests assert the intended behaviour and are expected to pass; the former
defects covered here are kept as regression tests.
"""

from __future__ import annotations

import asyncio
import copy
import hashlib
import itertools
import json
import struct
import sys
import tempfile
import time
import unittest
import warnings
from pathlib import Path

import httpx

warnings.filterwarnings("ignore", message=r"Using `httpx` with `starlette\.testclient` is deprecated.*")
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "gateway") not in sys.path:
    sys.path.insert(0, str(ROOT / "gateway"))

from smartcar_debug import agent_protocol as wire
from smartcar_debug.serial_device import SerialTransport
from smartcar_debug.agent_protocol import FEATURE_LOG  # noqa: E402
from smartcar_debug.app import create_app  # noqa: E402
from smartcar_debug.index import digest  # noqa: E402
from smartcar_debug.mock import MockTransport, demo_index  # noqa: E402
from smartcar_debug.remote import RemoteTransport  # noqa: E402
from smartcar_debug.settings import Settings  # noqa: E402
from smartcar_debug.store import Store  # noqa: E402
from smartcar_debug.workbench import Workbench  # noqa: E402

TOKEN = "p0-flash-token"
TOKEN_HASH = hashlib.sha256(TOKEN.encode()).hexdigest()


def wait_for(predicate, timeout=3.0, interval=0.05):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(interval)
    return predicate()


def create_gateway(testcase, *, mode="host", demo=True, pairing=None, data_dir=None,
                   edge_id="", client_options=None):
    if data_dir is None:
        temp = tempfile.TemporaryDirectory()
        testcase.addCleanup(temp.cleanup)
        data_dir = Path(temp.name) / mode
    options = dict(mode=mode, data_dir=Path(data_dir), demo=demo, pairing=dict(pairing or {}),
                   edge_id=edge_id or ("edge-test" if mode == "edge" else ""))
    app = create_app(Settings(**options))
    client = TestClient(app, raise_server_exceptions=False, **(client_options or {}))
    client.__enter__()
    testcase.addCleanup(client.__exit__, None, None, None)
    return app, client


class FakeRemote(RemoteTransport):
    """In-process remote transport: no sockets, canned Edge answers."""

    def __init__(self, answers=None, error=None, device_id="mcu-1"):
        super().__init__("http://127.0.0.1:9", "edge-x", "edge-x", "", "")
        self.answers = dict(answers or {})
        self.error = error
        self.remote = {"device_id": device_id, "param_flash": True}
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
        self.calls.append((method, route, kwargs))
        if self.error is not None:
            raise self.error
        return copy.deepcopy(self.answers.get(f"{method} {route}", {}))

    async def refresh(self):
        self.refreshes += 1


class NoFlashMock(MockTransport):
    """Demo MCU without the parameter-Flash capability bit."""

    features = FEATURE_LOG


class RefreshFailingRemote(FakeRemote):
    """Remote transport whose managed/recover succeeds but refresh then fails."""

    async def refresh(self):
        self.refreshes += 1
        raise httpx.ConnectError("refresh connection refused")


class GatewayCase(unittest.TestCase):
    mode = "host"

    def setUp(self):
        self.app, self.client = create_gateway(self, mode=self.mode)
        self.bench = self.app.state.bench
        snapshot = self.snapshot()
        self.device = snapshot["devices"][0]
        self.device_id = self.device["device_id"]
        self.build_id = self.device["build_id"]
        self.variables = list(self.bench.devices[self.device_id].variables)
        self.key = self.variables[0]
        self.key2 = self.variables[1]
        self._counter = itertools.count(1)

    def snapshot(self):
        response = self.client.get("/api/v1/workspace")
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def session(self, device_id=None):
        return self.bench.devices[device_id or self.device_id].backend.session

    def index_digest(self, device_id=None):
        return self.bench.devices[device_id or self.device_id].index["digest"]

    def change(self, **command):
        snapshot = self.snapshot()
        device_id = command.get("device_id") or self.device_id
        body = dict(request_id=f"req-{next(self._counter)}", client_id="p0-tests",
                    base_revision=snapshot["revision"], device_id=device_id,
                    session_id=self.session(device_id))
        body.update(command)
        return self.client.post("/api/v1/workspace", json=body)

    def change_for(self, device_id, **command):
        return self.change(device_id=device_id, session_id=self.session(device_id), **command)

    def ok_change(self, **command):
        response = self.change(**command)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def activate(self, name):
        self.ok_change(action="scheme_create", name=name)
        return self.ok_change(action="scheme_load", name=name)

    def apply_groups(self, groups, **extra):
        extra.setdefault("base_groups_revision", self.snapshot()["groups_revision"])
        response = self.change(action="groups_apply", groups=groups, **extra)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def group(self, group_id, name, variables, **extra):
        value = {"id": group_id, "name": name, "variables": dict(variables),
                 "build_id": self.build_id, "log_sites": [], "log_period_ms": 100,
                 "log_alarm": False}
        value.update(extra)
        return value

    def current(self, device_id=None):
        backend = self.bench.devices[device_id or self.device_id].backend
        return {key: period for key, (_, period) in backend.current.items()}

    def demand(self, device_id=None):
        response = self.client.get("/api/v1/demand", params={
            "device_id": device_id or self.device_id})
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def flash(self, device_id=None):
        response = self.client.get("/api/v1/flash", params={"device_id":
                                                             device_id or self.device_id})
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def write_persist(self, value, *, write_version=0, persist=True, key=None, index=None):
        return self.change(action="write", key=key or self.key, value=value,
                           index=index or self.index_digest(), write_version=write_version,
                           persist=persist)


class DemandTests(GatewayCase):
    def test_demand_shape_and_unknown_device(self):
        empty = self.demand()
        self.assertEqual(empty["device_id"], self.device_id)
        self.assertEqual(empty["build_id"], self.build_id)
        self.assertTrue(empty["session_id"])
        self.assertEqual(empty["variables"], {})
        self.assertEqual(empty["log_sites"], {})
        # The selected device is the default when device_id is omitted.
        default = self.client.get("/api/v1/demand").json()
        self.assertEqual(default["device_id"], self.device_id)
        response = self.client.get("/api/v1/demand", params={"device_id": "nope"})
        self.assertEqual(response.status_code, 404)

    def test_demand_merges_group_temporary_and_mcp(self):
        self.activate("需求")
        self.apply_groups([self.group("g-fast", "速度环", {self.key: 5})])
        # MCP/AI demand is represented by ``bench.external_demand``; the next
        # configure (temporary watch add) must merge it into the physical demand.
        self.bench.external_demand = {self.device_id: {self.key: 2}}
        temporary = self.change(action="watch_temporary", key=self.key, period=20)
        self.assertEqual(temporary.status_code, 200, temporary.text)

        view = self.demand()["variables"]
        item = view[self.key]
        self.assertEqual(item["requested_period_ms"], 2)
        self.assertEqual(item["effective_period_ms"], 2)
        consumers = {entry["consumer"]: entry for entry in item["consumers"]}
        self.assertEqual(consumers["group:g-fast"]["period_ms"], 5)
        self.assertEqual(consumers["group:g-fast"]["kind"], "group")
        self.assertEqual(consumers["temporary"]["period_ms"], 20)
        self.assertEqual(consumers["temporary"]["kind"], "temporary")
        self.assertEqual(consumers["mcp"]["period_ms"], 2)
        self.assertEqual(consumers["mcp"]["kind"], "mcp")
        self.assertEqual(item["name"], "a")
        self.assertEqual(item["type_name"], "unsigned")
        self.assertEqual(item["size"], 4)
        # The MCU only receives the merged (fastest) period.
        self.assertEqual(self.current(), {self.key: 2})

    def test_demand_plot_consumer_is_separate_from_watch(self):
        """Regression: action="plot" writes top-level plots as its own demand."""

        plotted = self.ok_change(action="plot", key=self.key2, period=10)
        self.assertEqual(plotted["plots"][self.device_id], {self.key2: 10})
        item = self.demand()["variables"][self.key2]
        self.assertEqual(item["effective_period_ms"], 10)
        self.assertEqual(item["consumers"][0]["kind"], "plot")
        self.assertEqual(self.current(), {self.key2: 10})

    def test_demand_legacy_watch_consumer_without_scheme(self):
        changed = self.ok_change(action="watch", key=self.key, period=7)
        self.assertEqual(changed["watch"], {self.device_id: {self.key: 7}})
        item = self.demand()["variables"][self.key]
        self.assertEqual(item["requested_period_ms"], 7)
        self.assertEqual(item["effective_period_ms"], 7)
        self.assertEqual(item["consumers"][0]["kind"], "watch")
        self.assertEqual(self.current(), {self.key: 7})


class FlashTests(GatewayCase):
    def test_flash_list_empty_supported_and_unknown_device(self):
        body = self.flash()
        self.assertEqual(set(body), {"device_id", "build_id", "boot_id", "supported", "records", "boot_list"})
        self.assertEqual(body["device_id"], self.device_id)
        self.assertEqual(body["build_id"], self.build_id)
        self.assertEqual(body["boot_id"], self.bench.devices[self.device_id].backend.boot_id)
        self.assertTrue(body["supported"])
        self.assertEqual(body["records"], [])
        self.assertEqual(body["boot_list"]["entries"], [])
        alias = self.client.get("/api/v1/flash/records", params={"device_id": self.device_id})
        self.assertEqual(alias.status_code, 200, alias.text)
        self.assertEqual(alias.json(), body)
        self.assertEqual(self.client.get("/api/v1/flash", params={
            "device_id": "nope"}).status_code, 404)

    def test_unsupported_firmware_reports_capability_and_rejects_persist(self):
        index = demo_index("noflash")
        backend = NoFlashMock(index)
        self.bench.add_device("noflash", "noflash", backend, index)
        body = self.flash("noflash")
        self.assertFalse(body["supported"])
        self.assertEqual(body["records"], [])
        self.ok_change(action="select", device_id="noflash")
        response = self.change_for("noflash", action="write",
                                   key=index["variables"][0]["key"], value=1,
                                   index=index["digest"], write_version=0, persist=True)
        self.assertEqual(response.status_code, 422, response.text)
        self.assertIn("Flash", response.text)
        # RAM-only writes are still allowed on such firmware.
        ram = self.change_for("noflash", action="write", key=index["variables"][0]["key"],
                              value=1, index=index["digest"], write_version=0, persist=False)
        self.assertEqual(ram.status_code, 200, ram.text)
        self.assertEqual(ram.json()["state"], "verified")

    def test_write_persist_records_verified_boot_state(self):
        response = self.write_persist(42)
        self.assertEqual(response.status_code, 200, response.text)
        result = response.json()
        self.assertEqual(result["state"], "verified")
        self.assertEqual(result["value"], 42)
        self.assertEqual(result["flash"], "saved")
        record = result["flash_record"]
        self.assertEqual(record["device_id"], self.device_id)
        self.assertEqual(record["build_id"], self.build_id)
        self.assertEqual(record["var_key"], self.key)
        self.assertEqual(record["name"], "a")
        self.assertEqual(record["raw_hex"], "2a000000")
        self.assertEqual(record["value"], 42)
        self.assertEqual(record["writer"], "local")
        self.assertEqual(record["result"], "saved")
        self.assertEqual(record["boot_id"], self.bench.devices[self.device_id].backend.boot_id)
        self.assertIsInstance(record["confirmed_at"], int)

        body = self.flash()
        self.assertEqual(len(body["records"]), 1)
        row = body["records"][0]
        self.assertEqual(row["state"], "verified_this_boot")
        self.assertEqual(row["current_value"], 42)
        self.assertEqual(row["index_digest"], self.index_digest())
        confirmed_at = row["confirmed_at"]

        # MCU reboot (new boot token) downgrades the record to "last_confirmed".
        backend = self.bench.devices[self.device_id].backend
        old_boot = backend.boot_id
        backend.reset()
        body = self.flash()
        self.assertNotEqual(body["boot_id"], old_boot)
        self.assertEqual(len(body["records"]), 1)
        self.assertEqual(body["records"][0]["state"], "last_confirmed")
        self.assertEqual(body["records"][0]["value"], 42)
        self.assertEqual(body["records"][0]["confirmed_at"], confirmed_at)

    def test_unconfirmed_flash_does_not_overwrite_confirmed_record(self):
        self.assertEqual(self.write_persist(42).status_code, 200)
        confirmed = self.flash()["records"][0]
        backend = self.bench.devices[self.device_id].backend

        # 1) Write ACK lost -> unknown, no PERSIST, previous record untouched.
        backend.write_faults[2] = "ack_lost"
        lost = self.write_persist(43, write_version=1)
        self.assertEqual(lost.status_code, 200, lost.text)
        self.assertEqual(lost.json()["state"], "unknown")
        self.assertNotIn("flash", lost.json())
        body = self.flash()
        self.assertEqual(len(body["records"]), 1)
        self.assertEqual(body["records"][0]["value"], 42)
        self.assertEqual(body["records"][0]["confirmed_at"], confirmed["confirmed_at"])

        # 2) PERSIST times out after a verified RAM write -> flash unknown.
        original = backend.persist

        async def timeout_persist(variable, data):
            raise TimeoutError("模拟 PERSIST 未确认")

        backend.persist = timeout_persist
        try:
            unknown = self.write_persist(44, write_version=2)
        finally:
            backend.persist = original
        self.assertEqual(unknown.status_code, 200, unknown.text)
        self.assertEqual(unknown.json()["state"], "verified")
        self.assertEqual(unknown.json()["flash"], "unknown")
        self.assertIn("未确认", unknown.json()["detail"])
        self.assertNotIn("flash_record", unknown.json())
        self.assertEqual(self.flash()["records"][0]["value"], 42)
        self.assertEqual(backend.flash_values[self.key], 42)

        # 3) A record whose PERSIST result is not "saved" is rejected by the
        #    ledger without touching the confirmed row.
        with self.assertRaises(ValueError):
            self.bench.flash_records.save(dict(
                device_id=self.device_id, build_id=self.build_id, var_key=self.key,
                name="a", type_name="unsigned", size=4, address=0x20000000,
                raw_hex="2b000000", value=43, result="unknown", boot_id="boot",
                index_digest=self.index_digest()))
        self.assertEqual(self.flash()["records"][0]["value"], 42)

    def test_scheme_switch_does_not_erase_flash(self):
        self.assertEqual(self.write_persist(42).status_code, 200)
        before = self.flash()["records"]
        backend = self.bench.devices[self.device_id].backend
        counters = dict(backend.counters)
        self.activate("Flash切换")
        self.apply_groups([self.group("g1", "组", {self.key: 5})])
        self.activate("另一方案")
        self.apply_groups([self.group("g2", "组", {self.key: 7})])
        self.ok_change(action="scheme_load", name="Flash切换")
        self.assertEqual(self.flash()["records"], before)
        self.assertEqual(int(backend.counters.get("WRITE", 0)), int(counters.get("WRITE", 0)))
        self.assertEqual(int(backend.counters.get("PERSIST", 0)), int(counters.get("PERSIST", 0)))

    def test_flash_requires_edit_permission_on_edge(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        app = create_app(Settings(mode="edge", data_dir=Path(temp.name) / "edge", demo=True,
                                  edge_id="edge-test", pairing={"pc": TOKEN_HASH}))
        with TestClient(app, base_url="https://testserver",
                        client=("203.0.113.10", 50000), raise_server_exceptions=False) as client:
            self.assertEqual(client.get("/api/v1/flash", params={
                "device_id": "edge-test-mcu"}).status_code, 403)
            self.assertEqual(client.post("/api/v1/workspace", json={
                "request_id": "r", "client_id": "c", "base_revision": 0}).status_code, 403)

    def test_flash_for_remote_device_uses_edge_ledger(self):
        remote = FakeRemote({"GET flash": {"records": [{"var_key": "k", "state": "last_confirmed"}],
                                           "supported": True, "boot_id": "edge-boot"}})
        self.bench.add_device("edge-flash", "edge-flash", remote)
        response = self.client.get("/api/v1/flash", params={"device_id": "edge-flash"})
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body["device_id"], "edge-flash")
        self.assertEqual(body["source"], "edge")
        self.assertEqual(body["records"], [{"var_key": "k", "state": "last_confirmed"}])
        self.assertTrue(any(call[:2] == ("GET", "flash") for call in remote.calls))


class BootWireTests(unittest.IsolatedAsyncioTestCase):
    async def test_serial_commands_and_bounds(self):
        build = bytes(range(16))
        address = 0x20000004
        entry = struct.pack("<IBI", address, 4, 42)
        payload = build + b"\x01" + entry
        serial = SerialTransport("unused", 115200)
        serial.features, serial.build_id = wire.FEATURE_PARAM_LIST, build.hex()
        calls = []

        async def command(cmd, data=b"", **kwargs):
            calls.append((cmd, data, kwargs.get("expect")))
            return payload

        serial.command = command
        self.assertEqual(await serial.boot_entries(), {address: entry[5:]})
        from types import SimpleNamespace
        await serial.remove_parameter(SimpleNamespace(address=address, size=4), entry[5:], build.hex())
        self.assertEqual(calls, [(23, b"", 23), (24, build + entry, None)])
        for invalid in [payload[:-1], payload + b"x", bytes(16) + payload[16:], build + b"!",
                        build + b"\x02" + entry * 2, payload[:18],
                        *(build + b"\x01" + struct.pack("<IBI", a, n, 42)
                          for a, n in [(0, 4), (address, 3), (address + 1, 4), (0x40000000, 4)])]:
            with self.assertRaises(wire.ProtocolError):
                wire.parse_param_list(invalid, build.hex())


class BootListTests(GatewayCase):
    def setUp(self):
        super().setUp()
        self.unit = self.bench.devices[self.device_id]
        self.backend = self.unit.backend
        self.remove = dict(action="flash_remove", key=self.key, index=self.index_digest(),
                           build_id=self.build_id, expected_hex="2a000000")

    def test_confirmed_removal_keeps_ram_and_history(self):
        self.assertEqual(self.write_persist(42).status_code, 200)
        self.assertEqual(self.write_persist(43, write_version=1, persist=False).status_code, 200)
        boot = self.flash()["boot_list"]
        row, = boot["entries"]
        self.assertEqual((row["var_key"], row["value"], row["current_value"]), (self.key, 42, 43))
        for _ in range(2):
            self.assertEqual(self.ok_change(**self.remove, request_id="once")["state"], "removed")
        self.assertEqual(self.backend.counters["REMOVE"], 1)
        self.assertEqual(self.backend.values[self.key], 43)
        self.assertEqual(self.flash()["records"][0]["value"], 42)
        self.assertEqual(self.flash()["boot_list"]["entries"], [])

    def test_changed_target_and_malformed_requests(self):
        self.write_persist(42)
        for field, value in (("expected_hex", "00" * 4), ("build_id", ""), ("index", "old"),
                             ("session_id", "old"), ("base_revision", -1)):
            self.assertEqual(self.change(**dict(self.remove, **{field: value})).status_code, 409)
        self.assertEqual(self.change(**dict(self.remove, expected_hex="xx")).status_code, 422)
        self.assertFalse(self.backend.counters["REMOVE"])

    def test_query_errors_legacy_and_unmatched(self):
        self.backend.flash_data[0x20000100] = b"x"
        self.assertNotIn("var_key", self.flash()["boot_list"]["entries"][0])

        async def lost():
            raise TimeoutError()

        self.backend.boot_entries = lost
        self.assertNotIn("boot_list", self.flash())
        self.backend.features = wire.FEATURE_PARAM_FLASH
        self.assertNotIn("boot_list", self.flash())
        self.assertEqual(self.change(**self.remove).status_code, 422)

    def test_ack_without_removal_and_lost_ack(self):
        self.write_persist(42)

        async def unchanged(*args):
            pass

        async def lost(*args):
            raise TimeoutError()

        for operation in (unchanged, lost):
            self.backend.remove_parameter = operation
            self.assertEqual(self.ok_change(**self.remove)["state"], "unknown")

    def test_remote_maps_identity_and_revisions(self):
        remote = FakeRemote()
        remote.index, remote.build_id = self.unit.index, self.build_id
        boot = dict(self.flash()["boot_list"], device_id="mcu-1", session_id=remote.session)
        remote.answers["GET flash"] = dict(device_id="mcu-1", build_id=self.build_id, boot_list=boot)
        remote.answers["POST workspace"] = dict(device_id="mcu-1", state="removed")
        self.bench.add_device("remote", "remote", remote, remote.index)
        self.assertEqual(self.flash("remote")["boot_list"]["device_id"], "remote")
        boot["session_id"] = "expired"
        self.assertNotIn("boot_list", self.flash("remote"))
        command = dict(self.remove, device_id="remote", control_id="lease", edge_revision=3)
        self.assertEqual(self.change(**command).status_code, 409)
        self.ok_change(action="select", device_id="remote")
        self.assertEqual(self.change(**dict(command, edge_revision=2)).status_code, 409)
        self.assertEqual(self.ok_change(**command)["device_id"], "remote")
        body = remote.calls[-1][2]["json"]
        self.assertEqual((body["device_id"], body["base_revision"], body["control_id"]), ("mcu-1", 3, "lease"))


class EdgeBootListTests(GatewayCase):
    mode = "edge"

    def test_lease_and_identity(self):
        control = self.ok_change(action="control")["control_id"]
        self.ok_change(action="write", key=self.key, index=self.index_digest(), value=42,
                       persist=True, control_id=control)
        command = dict(action="flash_remove", key=self.key, index=self.index_digest(),
                       build_id=self.build_id, expected_hex="2a000000")
        self.assertEqual(self.change(**command).status_code, 409)
        self.assertEqual(self.change(**command, control_id=control, client_id="other").status_code, 409)
        self.assertEqual(self.ok_change(**command, control_id=control)["state"], "removed")


class VofaTests(GatewayCase):
    def start_body(self, **overrides):
        body = {"action": "start", "device_id": self.device_id,
                "session_id": self.session(), "index": self.index_digest(),
                "keys": [self.key], "port": 9871, "period_ms": 20}
        body.update(overrides)
        return body

    def test_status_shape_and_capabilities(self):
        response = self.client.get("/api/v1/vofa")
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertFalse(body["active"])
        self.assertEqual(body["selection"]["wave"], {"keys": [], "period_ms": 20, "port": 9871})
        self.assertEqual(body["selection"]["log"], {"sites": [], "port": 9872})
        self.assertEqual(body["log_forwarding"], "plugin")
        self.assertEqual(body["capabilities"],
                         {"gateway_wave": True, "gateway_log": False, "firewater": False})

    def test_start_creates_demand_and_stop_releases_it(self):
        response = self.client.post("/api/v1/vofa", json=self.start_body())
        self.assertEqual(response.status_code, 200, response.text)
        started = response.json()
        self.assertTrue(started["active"])
        self.assertEqual(started["device_id"], self.device_id)
        self.assertEqual(started["keys"], [self.key])
        self.assertEqual(started["channels"], ["source_s", "a"])
        self.assertEqual(started["period_ms"], 20)
        self.assertEqual(started["port"], 9871)
        self.assertIsInstance(started["sent"], int)
        self.assertEqual(self.current(), {self.key: 20})
        view = self.demand()["variables"][self.key]
        self.assertEqual(view["effective_period_ms"], 20)
        self.assertEqual(view["consumers"][0]["kind"], "vofa_wave")
        sent = wait_for(lambda: self.client.get("/api/v1/vofa").json().get("sent"))
        self.assertGreaterEqual(sent, 1)

        stopped = self.client.post("/api/v1/vofa", json=dict(self.start_body(), action="stop"))
        self.assertEqual(stopped.status_code, 200, stopped.text)
        self.assertFalse(stopped.json()["active"])
        self.assertEqual(self.current(), {})
        self.assertEqual(self.demand()["variables"], {})

    def test_select_saves_selection_without_starting(self):
        selected = self.client.post("/api/v1/vofa", json=dict(
            self.start_body(), action="select", keys=[self.key, self.key2],
            port=9873, period_ms=25))
        self.assertEqual(selected.status_code, 200, selected.text)
        self.assertFalse(selected.json()["active"])
        status = self.client.get("/api/v1/vofa").json()
        self.assertEqual(status["selection"]["wave"],
                         {"keys": [self.key, self.key2], "port": 9873, "period_ms": 25})
        self.assertEqual(self.snapshot()["vofa"]["wave"],
                         {"keys": [self.key, self.key2], "port": 9873, "period_ms": 25})
        self.assertEqual(self.current(), {})

    def test_select_persists_into_active_scheme(self):
        self.activate("波形")
        response = self.client.post("/api/v1/vofa", json=dict(
            self.start_body(), action="select", keys=[self.key], port=9871, period_ms=30))
        self.assertEqual(response.status_code, 200, response.text)
        scheme = self.snapshot()["schemes"]["波形"]
        self.assertEqual(scheme["vofa"]["wave"],
                         {"keys": [self.key], "port": 9871, "period_ms": 30})
        self.assertEqual(self.client.get("/api/v1/vofa").json()["selection"]["wave"],
                         {"keys": [self.key], "port": 9871, "period_ms": 30})

    def test_start_validation_and_session_checks(self):
        cases = [
            (dict(self.start_body(), session_id="stale"), 409),
            (dict(self.start_body(), index="0" * 64), 409),
            (dict(self.start_body(), keys=[self.key, self.key]), 422),
            (dict(self.start_body(), keys=["not-a-key"]), 422),
            (dict(self.start_body(), keys=[]), 422),
            (dict(self.start_body(), keys=[self.key] * 33), 422),
            (dict(self.start_body(), port=80), 422),
            (dict(self.start_body(), period_ms=0), 422),
            (dict(self.start_body(), action="pause"), 422),
        ]
        for body, expected in cases:
            response = self.client.post("/api/v1/vofa", json=body)
            self.assertEqual(response.status_code, expected, (body, response.text))
        self.assertEqual(self.current(), {})

    def test_vofa_status_is_local_only_and_start_is_host_only(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        app = create_app(Settings(mode="edge", data_dir=Path(temp.name) / "edge", demo=True,
                                  edge_id="edge-test"))
        with TestClient(app, base_url="https://testserver",
                        client=("203.0.113.10", 50000), raise_server_exceptions=False) as client:
            self.assertEqual(client.get("/api/v1/vofa").status_code, 403)
        with TestClient(app, raise_server_exceptions=False) as client:
            response = client.post("/api/v1/vofa", json={"action": "stop"})
            self.assertEqual(response.status_code, 403, response.text)
            self.assertIn("Host", response.text)


class ReconnectTests(GatewayCase):
    def test_reconnect_requires_a_bounded_object_when_a_body_is_present(self):
        for path in ("/api/v1/managed/recover", f"/api/v1/devices/{self.device_id}/reconnect"):
            for body in (b"[]", b"null", b'{"session_id":{}}', b'{"'):
                with self.subTest(path=path, body=body):
                    self.assertEqual(self.client.post(path, content=body).status_code, 422)
            self.assertEqual(self.client.post(path, content=b" " * 32769).status_code, 413)

    def test_unknown_device_is_404(self):
        response = self.client.post("/api/v1/devices/nope/reconnect", json={})
        self.assertEqual(response.status_code, 404, response.text)

    def test_host_device_without_known_port_is_422(self):
        response = self.client.post(f"/api/v1/devices/{self.device_id}/reconnect", json={})
        self.assertEqual(response.status_code, 422, response.text)
        self.assertIn("串口", response.text)

    def test_host_reconnect_uses_known_stable_port_and_returns_handshake(self):
        from unittest import mock

        entry = {"port": "COM_TEST", "stable_id": "usb-test", "name": "Test board"}
        device_key = "serial-" + digest("usb-test")[:16]
        index = demo_index("serial-test")
        backend = MockTransport(index)
        self.bench.add_device(device_key, "Test board", backend, index)
        self.bench.serial_paths[device_key] = "COM_TEST"
        fake_connect = mock.AsyncMock(return_value={
            "state": "online", "paused": False, "retry_at": None, "last_error": "",
            "connected_device": device_key,
        })
        with mock.patch("smartcar_debug.workbench.ports", return_value=[entry]), \
                mock.patch.object(self.bench, "connect_serial", fake_connect):
            response = self.client.post(f"/api/v1/devices/{device_key}/reconnect",
                                        json={"session_id": "stale-session"})
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body["device_id"], device_key)
        self.assertEqual(body["state"], "online")
        self.assertFalse(body["paused"])
        self.assertIsNone(body["retry_at"])
        self.assertEqual(body["last_error"], "")
        self.assertEqual(body["managed"]["state"], "online")
        handshake = body["handshake"]
        self.assertEqual(handshake["transport"], "usb_cdc")
        self.assertEqual(handshake["protocol"], 2)
        self.assertEqual(handshake["build_id"], index["build_id"])
        self.assertEqual(handshake["slots"], 32)
        self.assertEqual(handshake["min_period"], 1)
        self.assertTrue(handshake["param_flash"])
        self.assertEqual(body["snapshot"]["type"], "snapshot")
        fake_connect.assert_awaited_once_with("usb-test", "COM_TEST")

    def test_edge_reconnect_requires_managed_serial(self):
        app, client = create_gateway(self, mode="edge")
        bench = app.state.bench
        device_id = next(iter(bench.devices))
        session = bench.devices[device_id].backend.session
        correct = client.post(f"/api/v1/devices/{device_id}/reconnect",
                              json={"session_id": session})
        self.assertEqual(correct.status_code, 422, correct.text)
        self.assertIn("Edge 串口", correct.text)
        stale = client.post(f"/api/v1/devices/{device_id}/reconnect",
                            json={"session_id": "stale"})
        self.assertEqual(stale.status_code, 409, stale.text)
        self.assertIn("会话", stale.text)
        missing = client.post(f"/api/v1/devices/{device_id}/reconnect", json={})
        self.assertEqual(missing.status_code, 422, missing.text)

    def test_remote_reconnect_and_proxy_endpoints(self):
        remote = FakeRemote({
            "POST managed/recover": {"state": "retrying", "paused": False,
                                     "retry_at": 123456789, "last_error": "握手失败"},
            "GET demand": {"variables": {"k": {"effective_period_ms": 2}}, "log_sites": {}},
            "GET flash": {"records": [], "supported": True, "boot_id": "edge-boot"},
            "GET schemes/export": {"format": "smartcar-scheme", "version": 1,
                                   "scheme": {"name": "远程"}},
            "POST schemes/import": {"import_report": {"unmatched": {}}},
        })
        self.bench.add_device("edge-fake", "edge-fake", remote)
        stale = self.client.post("/api/v1/devices/edge-fake/reconnect", json={"session_id": "expired"})
        self.assertEqual(stale.status_code, 409)
        self.assertFalse(remote.calls)
        response = self.client.post("/api/v1/devices/edge-fake/reconnect", json={})
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body["device_id"], "edge-fake")
        self.assertEqual(body["state"], "retrying")
        self.assertFalse(body["paused"])
        self.assertEqual(body["retry_at"], 123456789)
        self.assertEqual(body["last_error"], "握手失败")
        self.assertEqual(body["managed"]["state"], "retrying")
        self.assertEqual(body["handshake"]["transport"], "remote")
        self.assertTrue(body["handshake"]["param_flash"])
        self.assertEqual(body["handshake"]["build_id"], "b" * 32)
        self.assertGreaterEqual(remote.refreshes, 1)
        self.assertTrue(any(call[:2] == ("POST", "managed/recover") for call in remote.calls))

        demand = self.client.get("/api/v1/demand", params={"device_id": "edge-fake"})
        self.assertEqual(demand.status_code, 200, demand.text)
        self.assertEqual(demand.json()["device_id"], "edge-fake")
        self.assertEqual(demand.json()["variables"], {"k": {"effective_period_ms": 2}})

        flash = self.client.get("/api/v1/flash", params={"device_id": "edge-fake"})
        self.assertEqual(flash.status_code, 200, flash.text)
        self.assertEqual(flash.json()["source"], "edge")

        exported = self.client.get("/api/v1/schemes/export",
                                   params={"device_id": "edge-fake", "scheme_id": "remote"})
        self.assertEqual(exported.status_code, 200, exported.text)
        self.assertEqual(exported.json()["scheme"]["name"], "远程")

        imported = self.client.post("/api/v1/schemes/import", json={
            "document": {"format": "smartcar-scheme", "version": 1, "scheme": {"name": "远程"}},
            "device_id": "edge-fake", "name": "远程导入"})
        self.assertEqual(imported.status_code, 200, imported.text)
        self.assertEqual(imported.json()["import_report"], {"unmatched": {}})

    def test_remote_http_error_maps_to_409(self):
        remote = FakeRemote(error=ValueError("Edge HTTP 503"))
        self.bench.add_device("edge-busy", "edge-busy", remote)
        response = self.client.post("/api/v1/devices/edge-busy/reconnect", json={})
        self.assertEqual(response.status_code, 409, response.text)
        self.assertIn("503", response.text)

    def test_unreachable_remote_gateway_maps_to_409(self):
        """Regression: an unreachable edge (httpx.ConnectError) maps to 409."""

        remote = FakeRemote(error=httpx.ConnectError("connection refused"))
        self.bench.add_device("edge-dead", "edge-dead", remote)
        response = self.client.post("/api/v1/devices/edge-dead/reconnect", json={})
        self.assertEqual(response.status_code, 409, response.text)

    def test_remote_refresh_failure_after_recover_maps_to_409(self):
        """Regression: a refresh failure after a successful recover maps to 409."""

        remote = RefreshFailingRemote({"POST managed/recover": {
            "state": "online", "paused": False, "retry_at": None, "last_error": ""}})
        self.bench.add_device("edge-refresh", "edge-refresh", remote)
        response = self.client.post("/api/v1/devices/edge-refresh/reconnect", json={})
        self.assertEqual(response.status_code, 409, response.text)

    def test_closed_remote_client_is_a_retryable_value_error(self):
        async def scenario():
            remote = RemoteTransport("http://127.0.0.1:9", "远端车", "edge-closed", "", "")
            await remote.close()
            with self.assertRaisesRegex(ValueError, "重新连接香橙派"):
                await remote.request("GET", "workspace")

        asyncio.run(scenario())

    def test_failed_remote_rejoin_keeps_previous_transport_open(self):
        old = FakeRemote()
        old.endpoint = "http://old"
        key = "edge-" + digest("edge-x")[:16]
        self.bench.add_device(key, "旧车", old)
        attempts = []

        class FailingRemote:
            def __init__(self, *_args, **_kwargs):
                self.index = None
                self.closed = False
                attempts.append(self)

            async def connect(self):
                raise OSError("edge temporarily unavailable")

            async def close(self):
                self.closed = True

        import smartcar_debug.workbench as workbench_module
        original = workbench_module.RemoteTransport
        workbench_module.RemoteTransport = FailingRemote
        try:
            response = self.client.post("/api/v1/edges", json={
                "endpoint": "http://old", "edge_id": "edge-x", "alias": "新车",
            })
        finally:
            workbench_module.RemoteTransport = original
        self.assertEqual(response.status_code, 422, response.text)
        self.assertIs(self.bench.devices[key].backend, old)
        self.assertFalse(old.closed)
        self.assertTrue(attempts[0].closed)
        asyncio.run(old.close())

    def test_remote_disconnect_is_forwarded_without_closing_proxy_client(self):
        remote = FakeRemote({"POST workspace": {"type": "snapshot"}})
        self.bench.add_device("edge-fake-disconnect", "远端车", remote)
        response = self.change_for("edge-fake-disconnect", action="disconnect", edge_revision=3)
        self.assertEqual(response.status_code, 200, response.text)
        forwarded = [call for call in remote.calls
                     if call[:2] == ("POST", "workspace")
                     and call[2].get("json", {}).get("action") == "disconnect"]
        self.assertEqual(len(forwarded), 1)
        self.assertFalse(remote.closed)

    def test_edge_serial_selection_recovers_after_device_identity_changes(self):
        from unittest import mock

        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        path = Path(temp.name) / "edge"
        store = Store(path)
        self.addCleanup(store.db.close)
        settings = Settings(mode="edge", data_dir=path, edge_id="edge-test",
                            serial_port="COM_NEW")
        bench = Workbench(settings, store, "selection-test")

        old_index = demo_index("old")
        old_backend = MockTransport(old_index)
        old_backend.online = False
        bench.add_device("serial-old", "旧设备", old_backend, old_index)
        self.assertEqual(bench.config["selected"], "serial-old")

        entry = {"port": "COM_NEW", "stable_id": "usb-new", "name": "新设备"}
        new_index = demo_index("new")
        store.insert(new_index, "test")
        new_backend = MockTransport(new_index)

        class FakeSerialTransport:
            def __init__(self, _port, _baud):
                pass

            async def connect(self):
                return new_backend

        new_key = "serial-" + digest("usb-new")[:16]
        with mock.patch("smartcar_debug.workbench.ports", return_value=[entry]), \
                mock.patch("smartcar_debug.workbench.SerialTransport", FakeSerialTransport):
            result = asyncio.run(bench.connect_serial("usb-new", "COM_NEW"))
        self.assertEqual(list(bench.devices), [new_key])
        self.assertEqual(bench.config["selected"], new_key)
        self.assertEqual(result["selected"], new_key)
        self.assertTrue(old_backend.online is False)

        bench.config["selected"] = "serial-stale"
        with mock.patch("smartcar_debug.workbench.ports", return_value=[entry]):
            repaired = asyncio.run(bench.connect_serial("usb-new", "COM_NEW"))
        self.assertEqual(bench.config["selected"], new_key)
        self.assertEqual(repaired["selected"], new_key)


if __name__ == "__main__":
    unittest.main()
