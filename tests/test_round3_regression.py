"""Third-round audit: independent boundary / regression tests.

This file is deliberately self-contained: it uses only temporary data dirs,
local loopback HTTP and in-process mocks.  It never opens a serial port, talks
to an Orange Pi, records from a real MCU, or writes to a real vehicle/board.

Covered regressions include per-variable freshness and the following cases.

3. A runtime low-disk stop that drops 10 samples must not look like a clean
   completed recording.
4. Inverted ``from_ms``/``to_ms`` ranges on sessions/events/params (and the
   wired segments route) must be 422, not silently empty.
5. Explicit unknown ``device_id`` scheme actions must not create a local
   scheme; the 32-group cap is enforced across all builds of a device, and a
   32-group scheme can be exported and re-imported.
6. ``HistorySync`` detects a same-length tamper of an archived segment even
   when the gateway supplies no digest; a failed verification leaves no
   ``.part`` and can be repaired by a later sync.
7. The E2E harness never auto-stops a recording it cannot prove it started
   (lost/ambiguous start, or another client's active recording).

Run from the repository root::

    python -m unittest tests.test_round3_regression -v
"""

from __future__ import annotations

import contextlib
import copy
import hashlib
import importlib.util
import itertools
import json
from pathlib import Path
import re
import sys
import tempfile
import threading
import time
import unittest
import warnings
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import parse_qs, unquote, urlsplit

warnings.filterwarnings("ignore", message=r"Using `httpx` with `starlette\.testclient` is deprecated.*")
from fastapi.testclient import TestClient  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "gateway") not in sys.path:
    sys.path.insert(0, str(ROOT / "gateway"))

from smartcar_debug.app import create_app  # noqa: E402
from smartcar_debug.history import History  # noqa: E402
from smartcar_debug.history_sync import HistorySync  # noqa: E402
from smartcar_debug.mcp_tools import (  # noqa: E402
    GatewayClient,
    GatewayHttpError,
    McpToolkit,
    ToolError,
)
from smartcar_debug.recording import Recorder, Segment  # noqa: E402
from smartcar_debug.remote import RemoteTransport  # noqa: E402
from smartcar_debug.settings import Settings  # noqa: E402
from smartcar_debug.store import Store  # noqa: E402

E2E_SPEC = importlib.util.spec_from_file_location(
    "round3_e2e_host_edge_under_test", ROOT / "tools" / "e2e_host_edge.py")
assert E2E_SPEC is not None and E2E_SPEC.loader is not None
E2E = importlib.util.module_from_spec(E2E_SPEC)
E2E_SPEC.loader.exec_module(E2E)


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------


def wait_for(predicate, *, timeout=6.0, interval=0.02, message="condition"):
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        last = predicate()
        if last:
            return last
        time.sleep(interval)
    raise AssertionError(f"timeout waiting for {message}; last={last!r}")


class TestClientGateway(GatewayClient):
    """Adapt a FastAPI ``TestClient`` to the injectable MCP client interface."""

    def __init__(self, client: TestClient):
        self.client = client

    def request(self, method, route, *, params=None, body=None):
        response = self.client.request(method, route, params=params, json=body)
        if response.status_code >= 400:
            payload = None
            try:
                payload = response.json()
            except ValueError:
                payload = None
            detail = payload.get("detail") if isinstance(payload, dict) else response.text[:500]
            raise GatewayHttpError(response.status_code, method, route,
                                   detail=str(detail or ""), payload=payload)
        if not response.content:
            return None
        try:
            return response.json()
        except ValueError:
            return response.text


@contextlib.contextmanager
def host_gateway(**overrides):
    """Temporary demo Host + entered TestClient (no real hardware)."""

    temp = tempfile.TemporaryDirectory(prefix="smartcar-r3-regression-")
    folder = Path(temp.name)
    options = dict(mode="host", data_dir=folder / "host", demo=True)
    options.update(overrides)
    app = create_app(Settings(**options))
    try:
        with TestClient(app) as client:
            yield app, client, folder
    finally:
        # The TestClient lifespan closes the DB connection owned by its event
        # loop; a test that seeded history directly from this thread still has
        # its own companion SQLite connection, which must be closed before the
        # temporary directory can be removed on Windows.
        bench = getattr(getattr(app, "state", None), "bench", None)
        if bench is not None:
            try:
                bench.history.close()
            except Exception:  # noqa: BLE001 - best-effort cleanup
                pass
        temp.cleanup()


def make_toolkit(client_or_gateway, folder: Path, **kwargs) -> McpToolkit:
    gateway = client_or_gateway if isinstance(client_or_gateway, GatewayClient) \
        else TestClientGateway(client_or_gateway)
    options = {
        "client_id": "round3-regression",
        "audit_path": str(folder / "audit.jsonl"),
    }
    options.update(kwargs)
    return McpToolkit(gateway, **options)


@contextlib.contextmanager
def mcp_toolkit(client_or_gateway, folder: Path, **kwargs):
    toolkit = make_toolkit(client_or_gateway, folder, **kwargs)
    try:
        yield toolkit
    finally:
        try:
            toolkit.close()
        except Exception:  # noqa: BLE001 - cleanup only
            pass


def device_map(toolkit: McpToolkit) -> dict[str, dict]:
    result = toolkit.call_tool("smartcar_list_devices", {})
    return {item["device_id"]: item for item in result["devices"]}


def variable_map(toolkit: McpToolkit, device_id: str) -> dict[str, dict]:
    result = toolkit.call_tool("smartcar_search_variables", {
        "device_id": device_id, "limit": 50})
    return {item["name"]: item for item in result["variables"]}


def latest_entry(client: TestClient, device_id: str) -> dict:
    response = client.get("/api/v1/latest")
    assert response.status_code == 200, response.text
    return response.json().get(device_id) or {}


def subscribe(toolkit: McpToolkit, device_id: str, periods: dict[str, int]) -> None:
    toolkit.call_tool("smartcar_subscribe", {"device_id": device_id, "variables": dict(periods)})


def wait_per_key(client: TestClient, device_id: str, keys, *, timeout: float = 8.0) -> dict:
    keys = list(keys)

    def check():
        entry = latest_entry(client, device_id)
        per = entry.get("per_key")
        if not isinstance(per, dict):
            return None
        if all(isinstance(per.get(key), dict)
               and type(per[key].get("sampled_at_ms")) is int
               and per[key].get("sampled_at_ms") >= 0
               for key in keys):
            return entry
        return None

    return wait_for(check, timeout=timeout, message=f"per-key samples for {keys}")


class LatestPerKeyFreshnessTests(unittest.TestCase):
    """Round-3 finding 1: per-variable timestamps."""

    def _two_speed_case(self, *, slow_period=1000, fast_period=5, max_age=450):
        """Start Host demo with one fast and one slow subscribed variable."""

        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        app, client, folder = stack.enter_context(host_gateway())
        toolkit = stack.enter_context(mcp_toolkit(client, folder))
        devices = device_map(toolkit)
        device = devices["demo-a"]
        names = variable_map(toolkit, "demo-a")
        fast_key = names["a"]["key"]
        slow_key = names["speed"]["key"]
        subscribe(toolkit, "demo-a", {fast_key: fast_period, slow_key: slow_period})
        entry = wait_per_key(client, "demo-a", [fast_key, slow_key])
        return dict(app=app, client=client, folder=folder, toolkit=toolkit,
                    device=device, fast_key=fast_key, slow_key=slow_key,
                    entry=entry, max_age=max_age)

    def test_latest_reports_per_key_timestamps_and_distinguishes_slow_from_fast(self):
        ctx = self._two_speed_case()
        client, fast_key, slow_key = ctx["client"], ctx["fast_key"], ctx["slow_key"]
        entry = ctx["entry"]
        per = entry["per_key"]
        self.assertEqual(set(per), set(entry["values"]))
        self.assertEqual(set(entry["values"]), {fast_key, slow_key})

        now_ms = int(time.time() * 1000)
        for key in (fast_key, slow_key):
            meta = per[key]
            self.assertIsInstance(meta["sampled_at_ms"], int)
            self.assertNotIsInstance(meta["sampled_at_ms"], bool)
            self.assertLessEqual(abs(now_ms - meta["sampled_at_ms"]), 15_000)
            self.assertIsInstance(meta["age_ms"], int)
            self.assertGreaterEqual(meta["age_ms"], 0)
            self.assertIsInstance(meta["sequence"], int)
            self.assertIsInstance(meta["source_us"], int)
            self.assertEqual(meta["generation"], entry["generation"])
            self.assertEqual(meta["session_id"], entry["session_id"])

        self.assertIsInstance(entry["generation"], int)
        self.assertIsInstance(entry["sampled_at_ms"], int)
        self.assertIsInstance(entry["age_ms"], int)
        self.assertEqual(entry["age_ms"], min(meta["age_ms"] for meta in per.values()))

        # Let the slow key age past the threshold while the fast key keeps the
        # device-level age fresh.  This is the exact old blind spot: the device
        # is "fresh" but the target key's cached value is stale.
        max_age = ctx["max_age"]

        def slow_is_stale_but_device_fresh():
            latest = latest_entry(client, "demo-a")
            per_now = latest.get("per_key") or {}
            slow = per_now.get(slow_key) or {}
            fast = per_now.get(fast_key) or {}
            if (type(slow.get("age_ms")) is int and slow["age_ms"] > max_age + 80
                    and type(fast.get("age_ms")) is int and fast["age_ms"] < max_age // 2
                    and type(latest.get("age_ms")) is int and latest["age_ms"] < max_age // 2):
                return latest
            return None

        latest = wait_for(slow_is_stale_but_device_fresh, timeout=8,
                          message="slow key stale while device stays fresh")
        self.assertGreater(latest["per_key"][slow_key]["age_ms"], max_age)
        self.assertLessEqual(latest["age_ms"], max_age // 2)
        device_state = next(item for item in client.get("/api/v1/workspace").json()["devices"]
                            if item["device_id"] == "demo-a")
        self.assertEqual(device_state["sample_state"], "fresh")



def _recording_variable(key):
    return SimpleNamespace(
        key=key, name=key, file="app/main.c", unit="", scope="",
        line=10, address=0x20000000, size=4, encoding="signed",
        type_name="int32_t", section=".data", writable=True, readable=True,
    )


class _RecordingBackend:
    def __init__(self):
        self.session = "mcu-r3-session"
        self.build_id = "build-r3"
        self.boot_id = "boot-r3"
        self.online = True


class _RecordingDevice:
    def __init__(self, key="dev-r3"):
        self.key, self.name = key, "R3 Demo"
        self.backend = _RecordingBackend()
        self.index = {"digest": "idx-build-r3"}


class RuntimeLowDiskRegressionTests(unittest.TestCase):
    """Round-3 finding 3: a runtime disk drop accounts every unwritten sample."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="smartcar-r3-lowdisk-")
        self.root = Path(self.temp.name)
        self.store = Store(self.root / "data")
        self.recordings = self.root / "data" / "recordings"
        self.recordings.mkdir(parents=True)
        self.history = History(self.store, self.recordings)
        self.addCleanup(self._cleanup)

    def _cleanup(self):
        try:
            self.history.close()
        finally:
            try:
                self.store.db.close()
            finally:
                self.temp.cleanup()

    @staticmethod
    def _usage(free):
        return SimpleNamespace(total=free, used=0, free=free)

    def test_runtime_low_disk_dropping_ten_samples_is_incomplete_not_completed(self):
        """Start is accepted, then free space falls to 0 before a 10-sample batch."""

        variable = _recording_variable("v1")
        minimum = 4096
        disk = {"free": 1 << 40}
        recorder = Recorder(self.recordings, minimum, 1 << 30, 60, 1 << 28,
                            history=self.history)
        samples = [("v1", index + 1, 1_000_000 + (index + 1) * 1000, index + 1)
                   for index in range(10)]
        with patch("smartcar_debug.recording.shutil.disk_usage",
                   side_effect=lambda _path: self._usage(disk["free"])):
            # The start-time check sees plenty of free space and accepts the
            # recording; only afterwards does the disk run out.
            self.assertGreaterEqual(disk["free"], minimum)
            recorder.start(_RecordingDevice(), {"v1": (variable, 1000)})
            disk["free"] = 0
            recorder.feed(samples, 1)
            recorder.thread.join(5)
        self.assertFalse(recorder.thread.is_alive(), "writer thread did not stop")

        state = recorder.state()
        self.assertFalse(state["active"])
        self.assertEqual(state["reason"], "磁盘剩余空间不足")
        self.assertEqual(state["samples"], 0)
        self.assertEqual(state["dropped"], 10)
        self.assertEqual(state["disk_dropped"], 10)
        self.assertEqual(state["quota_dropped"], 0)
        self.assertEqual(state["gaps"], 1)
        self.assertEqual(state["remaining_bytes"], 0)

        sessions = self.history.list_sessions()
        self.assertEqual(sessions["total"], 1)
        session = sessions["sessions"][0]
        # The critical third-round assertion: not silently "completed".
        self.assertNotEqual(session["status"], "completed")
        self.assertEqual(session["status"], "incomplete")
        self.assertTrue(session["incomplete"])
        self.assertEqual(session["reason"], "磁盘剩余空间不足")
        self.assertEqual(session["samples"], 0)
        self.assertEqual(session["dropped"], 10)
        self.assertEqual(session["gaps"], 1)
        self.assertEqual(session["meta"]["disk_dropped"], 10)
        self.assertEqual(session["meta"]["quota_dropped"], 0)

        query = self.history.query_samples(session_id=session["session_id"])
        self.assertEqual(query["gap_count"], 1)
        self.assertEqual(query["missing_samples"], 10)
        gap = query["gaps"][0]
        self.assertEqual(gap["reason"], "disk_low")
        self.assertEqual(gap["var_key"], "v1")
        self.assertEqual(gap["missing"], 10)
        self.assertEqual((gap["from_seq"], gap["to_seq"]), (1, 10))
        self.assertEqual(gap["source"], "event")

        # No sample was persisted, so there must be no segment and no file on
        # disk claiming to hold data for this "completed" recording.
        self.assertEqual(self.history.list_segments(
            session_id=session["session_id"])["total"], 0)
        self.assertEqual(list(self.recordings.glob("*.mcap*")), [])


# ---------------------------------------------------------------------------
# 4. History time ranges: inverted bounds -> 422 (sessions/events/params/segments)
# ---------------------------------------------------------------------------


class HistoryTimeRangeRegressionTests(unittest.TestCase):
    """Round-3 finding 4: inverted time windows are validation errors, not empty."""

    T0 = 1_700_000_000_000
    SID = "a" * 32
    DEVICE = "dev-range-r3"
    BUILD = "b" * 32
    VAR = "c" * 32

    def setUp(self):
        self._host = host_gateway()
        self.app, self.client, self.folder = self._host.__enter__()
        self.addCleanup(lambda: self._host.__exit__(None, None, None))
        self.history = self.app.state.bench.history
        # The test thread opened a companion SQLite connection by seeding the
        # history directly; close it before the temp dir is removed (Windows
        # would otherwise report WinError 32 for gateway.sqlite3).
        self.addCleanup(self.history.close)
        self.history.start_session(self.SID, device_id=self.DEVICE,
                                   build_id=self.BUILD, started_at=self.T0,
                                   variables=[])
        self.history.record_event("log", session_id=self.SID, ts_ms=self.T0 + 1200,
                                  level="info", text="hello-range")
        self.history.record_param(self.SID, self.VAR, ts_ms=self.T0 + 1300,
                                  name="speed", result="verified",
                                  before=0, requested=1, readback=1, after=1,
                                  actor="round3")
        self.history.finish_session(self.SID, stopped_at=self.T0 + 5000,
                                    reason="用户停止", samples=0, status="completed")

    def test_inverted_ms_range_is_422_for_sessions_events_and_params(self):
        for resource in ("sessions", "events", "params"):
            with self.subTest(resource=resource):
                response = self.client.get(
                    f"/api/v1/history/{resource}",
                    params={"from_ms": self.T0 + 5000, "to_ms": self.T0 + 1000})
                self.assertEqual(response.status_code, 422,
                                 f"{resource}: {response.text}")
                self.assertEqual(response.json().get("detail"),
                                 "from_ms 不能大于 to_ms")

    def test_inverted_ms_range_is_422_even_when_data_exists_in_between(self):
        # The window (from=T0+2000, to=T0) contains real rows by value, yet an
        # inverted window must still be rejected instead of returning them or
        # silently returning an empty page.
        for resource in ("sessions", "events", "params"):
            with self.subTest(resource=resource):
                response = self.client.get(
                    f"/api/v1/history/{resource}",
                    params={"from_ms": self.T0 + 2000, "to_ms": self.T0})
                self.assertEqual(response.status_code, 422, response.text)
                self.assertEqual(response.json().get("detail"),
                                 "from_ms 不能大于 to_ms")

    def test_inverted_us_range_is_422_for_events_and_segments(self):
        response = self.client.get("/api/v1/history/events",
                                   params={"from_us": self.T0 * 1000 + 9000,
                                           "to_us": self.T0 * 1000 + 1000})
        self.assertEqual(response.status_code, 422, response.text)
        self.assertEqual(response.json().get("detail"), "from_us 不能大于 to_us")

        # segments HTTP route must be wired to the same validator (round-3
        # lead follow-up): both ms and us inverted windows are 422.
        for params in ({"from_ms": self.T0 + 5000, "to_ms": self.T0 + 1000},
                       {"from_us": self.T0 * 1000 + 9000,
                        "to_us": self.T0 * 1000 + 1000}):
            with self.subTest(params=params):
                response = self.client.get("/api/v1/history/segments", params=params)
                self.assertEqual(response.status_code, 422, response.text)
                self.assertIn("from_", response.json().get("detail", ""))

    def test_negative_and_non_integer_bounds_are_422(self):
        response = self.client.get("/api/v1/history/sessions",
                                   params={"from_ms": -1})
        self.assertEqual(response.status_code, 422, response.text)
        self.assertEqual(response.json().get("detail"), "from_ms 不能小于 0")
        response = self.client.get("/api/v1/history/events",
                                   params={"from_us": -1})
        self.assertEqual(response.status_code, 422, response.text)
        self.assertEqual(response.json().get("detail"), "from_us 不能小于 0")
        response = self.client.get("/api/v1/history/params",
                                   params={"from_ms": "abc"})
        self.assertEqual(response.status_code, 422, response.text)

    def test_valid_equal_zero_and_explicit_windows_still_work(self):
        # A real inclusive window returns the seeded rows.
        sessions = self.client.get("/api/v1/history/sessions", params={
            "from_ms": self.T0, "to_ms": self.T0 + 5000}).json()
        self.assertEqual(sessions["total"], 1)
        self.assertEqual(sessions["sessions"][0]["session_id"], self.SID)

        events = self.client.get("/api/v1/history/events", params={
            "from_ms": self.T0 + 1100, "to_ms": self.T0 + 1400}).json()
        self.assertGreaterEqual(events["total"], 1)
        self.assertEqual({item["kind"] for item in events["events"]}, {"log", "param"})
        self.assertTrue(all(self.T0 + 1100 <= item["ts_ms"] <= self.T0 + 1400
                            for item in events["events"]))
        self.assertTrue(any(item.get("text") == "hello-range"
                            for item in events["events"]))

        changes = self.client.get("/api/v1/history/params", params={
            "from_ms": self.T0 + 1250, "to_ms": self.T0 + 1400}).json()
        self.assertEqual(changes["total"], 1)
        self.assertEqual(changes["changes"][0]["var_key"], self.VAR)
        self.assertEqual(changes["changes"][0]["result"], "verified")

        # Equal bounds are valid and inclusive (session started exactly at T0).
        equal = self.client.get("/api/v1/history/sessions", params={
            "from_ms": self.T0, "to_ms": self.T0})
        self.assertEqual(equal.status_code, 200, equal.text)
        self.assertEqual(equal.json()["total"], 1)

        # Zero is a valid bound, not "unset"; no data exists at 1970-01-01.
        zero = self.client.get("/api/v1/history/sessions", params={
            "from_ms": 0, "to_ms": 0})
        self.assertEqual(zero.status_code, 200, zero.text)
        self.assertEqual(zero.json()["total"], 0)


# ---------------------------------------------------------------------------
# 5. Scheme target guard + cross-build 32-group cap
# ---------------------------------------------------------------------------


EDGE_KEY = "edge-r3"
EDGE_DEVICE = "serial-edge-r3"
EDGE_SESSION = "remote-session-r3"
EDGE_BUILD = "b" * 32


class _RecordingRemote(RemoteTransport):
    """In-process remote Edge double: records calls, returns canned answers."""

    def __init__(self):
        super().__init__("http://127.0.0.1:9", "远端车", "edge-r3", "", "")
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


class _GatewayHarness(unittest.TestCase):
    """Temporary demo Host + helpers for raw /workspace commands."""

    def setUp(self):
        self._host = host_gateway()
        self.app, self.client, self.folder = self._host.__enter__()
        self.addCleanup(lambda: self._host.__exit__(None, None, None))
        self.bench = self.app.state.bench
        self._counter = itertools.count(1)

    def snapshot(self) -> dict:
        response = self.client.get("/api/v1/workspace")
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def change_raw(self, **command):
        snapshot = self.snapshot()
        body = {
            "request_id": f"r3-regression-{next(self._counter)}",
            "client_id": "round3-regression",
            "base_revision": snapshot["revision"],
        }
        body.update(command)
        return self.client.post("/api/v1/workspace", json=body)


class SchemeTargetGuardRegressionTests(_GatewayHarness):
    """Round-3 finding 5a: explicit unknown device_id never mutates local schemes."""

    _GHOST_ACTIONS = (
        {"action": "scheme_create", "name": "幽灵新建"},
        {"action": "scheme_copy", "name": "幽灵复制", "source": "基地"},
        {"action": "scheme_save", "name": "基地"},
        {"action": "scheme_load", "name": "基地"},
        {"action": "scheme_rename", "name": "幽灵改名"},
        {"action": "scheme_delete", "name": "基地"},
    )

    def _prepare_local_scheme(self):
        selected = self.change_raw(action="select", device_id="demo-a")
        self.assertEqual(selected.status_code, 200, selected.text)
        created = self.change_raw(action="scheme_create", name="基地")
        self.assertEqual(created.status_code, 200, created.text)
        loaded = self.change_raw(action="scheme_load", name="基地")
        self.assertEqual(loaded.status_code, 200, loaded.text)
        return loaded.json()

    def test_explicit_unknown_device_id_does_not_create_or_touch_local_scheme(self):
        before = self._prepare_local_scheme()
        scheme_id = before["schemes"]["基地"]["id"]
        for action in self._GHOST_ACTIONS:
            command = dict(action, device_id="ghost-local-device")
            if command["action"] == "scheme_rename":
                command["scheme_id"] = scheme_id
            with self.subTest(action=command["action"]):
                response = self.change_raw(**command)
                self.assertEqual(response.status_code, 422, response.text)
                self.assertIn("找不到设备", response.text)
                fresh = self.snapshot()
                self.assertEqual(sorted(fresh["schemes"]), ["基地"])
                self.assertEqual(fresh["active_scheme"], "基地")
                self.assertEqual(fresh["schemes"]["基地"]["id"], scheme_id)
                self.assertEqual(fresh["revision"], before["revision"])
                self.assertEqual(fresh["groups_revision"], before["groups_revision"])

    def test_explicit_unknown_device_id_with_remote_selected_does_not_mutate_local(self):
        remote = _RecordingRemote()
        self.bench.add_device(EDGE_KEY, "远端车", remote)
        selected = self.change_raw(action="select", device_id=EDGE_KEY)
        self.assertEqual(selected.status_code, 200, selected.text)
        remote.calls.clear()
        baseline = self.snapshot()
        self.assertEqual(baseline["schemes"], {})
        self.assertIsNone(baseline["active_scheme"])

        for action in self._GHOST_ACTIONS:
            command = dict(action, device_id="ghost-edge-device")
            with self.subTest(action=command["action"]):
                response = self.change_raw(**command)
                self.assertEqual(response.status_code, 422, response.text)
                self.assertIn("找不到设备", response.text)
                self.assertEqual(remote.calls, [])
                fresh = self.snapshot()
                self.assertEqual(fresh["schemes"], {})
                self.assertIsNone(fresh["active_scheme"])
                self.assertEqual(fresh["revision"], baseline["revision"])

        # Positive control: omitting device_id with a remote selected still
        # proxies the scheme action to that Edge (the guard is only for an
        # explicitly named, non-existent target).
        proxied = self.change_raw(action="scheme_create", name="远端新建",
                                  edge_revision=3)
        self.assertEqual(proxied.status_code, 200, proxied.text)
        self.assertEqual(len([call for call in remote.calls
                              if call[:2] == ("POST", "workspace")]), 1)
        self.assertEqual(self.snapshot()["schemes"], {}, "remote action mutated Host schemes")


class CrossBuildGroupCapRegressionTests(_GatewayHarness):
    """Round-3 finding 5b: the 32-group cap counts all builds of one device."""

    def setUp(self):
        super().setUp()
        snapshot = self.snapshot()
        self.device_id = snapshot["devices"][0]["device_id"]
        selected = self.change_raw(action="select", device_id=self.device_id)
        self.assertEqual(selected.status_code, 200, selected.text)
        self.device = self.bench.devices[self.device_id]
        self.build_id = self.device.backend.build_id
        self.session = self.device.backend.session
        self.key = next(iter(self.device.variables))
        self.other_build = "c" * 32
        for action in ({"action": "scheme_create", "name": "跨固件"},
                       {"action": "scheme_load", "name": "跨固件"}):
            response = self.change_raw(**action)
            self.assertEqual(response.status_code, 200, response.text)

    def _group(self, group_id, build_id=None):
        return {
            "id": group_id,
            "name": f"组-{group_id}",
            "enabled": True,
            "build_id": self.build_id if build_id is None else build_id,
            "variables": {self.key: 5},
            "log_sites": [],
            "log_period_ms": 100,
            "log_alarm": False,
        }

    def _apply(self, groups, **extra):
        snapshot = self.snapshot()
        body = dict(
            device_id=self.device_id, session_id=self.session,
            action="groups_apply", groups=groups,
            base_groups_revision=snapshot["groups_revision"])
        body.update(extra)
        return self.change_raw(**body)

    def _stored(self, name="跨固件"):
        snapshot = self.snapshot()
        return snapshot, snapshot["schemes"][name].get("groups", {}).get(self.device_id, [])

    def _current_demand(self):
        return {key: period for key, (_, period) in self.device.backend.current.items()}

    def test_cross_build_total_is_capped_at_32_and_export_import_roundtrips(self):
        current_groups = [self._group(f"g{index:02d}") for index in range(32)]
        applied = self._apply(current_groups)
        self.assertEqual(applied.status_code, 200, applied.text)
        before_block, stored = self._stored()
        self.assertEqual(len(stored), 32)
        demand_before = self._current_demand()
        self.assertEqual(demand_before, {self.key: 5})

        # 32 groups for build A + 1 group for build B => 33 total: reject 422,
        # leave the stored scheme/revision/device demand untouched.
        other_one = [self._group("other-0", self.other_build)]
        rejected = self._apply(other_one, build_id=self.other_build)
        self.assertEqual(rejected.status_code, 422, rejected.text)
        self.assertIn("32", rejected.text)
        self.assertIn("上限", rejected.text)
        after_block, stored = self._stored()
        self.assertEqual(len(stored), 32)
        self.assertEqual({group["build_id"] for group in stored}, {self.build_id})
        self.assertEqual(after_block["revision"], before_block["revision"])
        self.assertEqual(after_block["groups_revision"], before_block["groups_revision"])
        self.assertEqual(self._current_demand(), demand_before)

        # Drop one current-build group (31) and add one other-build group:
        # 31 + 1 == 32 is allowed and both builds are kept side by side.
        reduced = self._apply(current_groups[:31])
        self.assertEqual(reduced.status_code, 200, reduced.text)
        mixed = self._apply(other_one, build_id=self.other_build)
        self.assertEqual(mixed.status_code, 200, mixed.text)
        mixed_snapshot, stored = self._stored()
        self.assertEqual(len(stored), 32)
        counts = {}
        for group in stored:
            counts[group["build_id"]] = counts.get(group["build_id"], 0) + 1
        self.assertEqual(counts, {self.build_id: 31, self.other_build: 1})
        # The current-build view only exposes the 31 applicable groups.
        self.assertEqual(len(mixed_snapshot["device_schemes"][self.device_id]["groups"]), 31)

        # 31 current + 2 other-build groups = 33: reject without changing state.
        other_two = [self._group("other-0", self.other_build),
                     self._group("other-1", self.other_build)]
        rejected_mixed = self._apply(other_two, build_id=self.other_build)
        self.assertEqual(rejected_mixed.status_code, 422, rejected_mixed.text)
        self.assertIn("32", rejected_mixed.text)
        unchanged, stored = self._stored()
        self.assertEqual(len(stored), 32)
        self.assertEqual(unchanged["revision"], mixed_snapshot["revision"])
        self.assertEqual(unchanged["groups_revision"], mixed_snapshot["groups_revision"])

        # Export contains all 32 groups across both builds; re-importing that
        # same document must not 422 (import counts the same all-build total).
        export = self.client.get("/api/v1/schemes/export", params={"name": "跨固件"})
        self.assertEqual(export.status_code, 200, export.text)
        document = export.json()
        self.assertEqual(document.get("format"), "smartcar-scheme")
        exported = document["scheme"]["groups"][self.device_id]
        self.assertEqual(len(exported), 32)
        self.assertEqual({group["build_id"] for group in exported},
                         {self.build_id, self.other_build})

        imported = self.client.post("/api/v1/schemes/import", json={
            "document": document, "name": "跨固件副本"})
        self.assertEqual(imported.status_code, 200, imported.text)
        imported_snapshot = imported.json()["snapshot"]
        self.assertIn("跨固件副本", imported_snapshot["schemes"])
        copied = imported_snapshot["schemes"]["跨固件副本"]["groups"][self.device_id]
        self.assertEqual(len(copied), 32)
        self.assertEqual(imported_snapshot["active_scheme"], "跨固件",
                         "import must not activate the copied scheme")


# ---------------------------------------------------------------------------
# 6. HistorySync: no-digest same-length tamper detection and repair
# ---------------------------------------------------------------------------


class _SyncArchiveGateway:
    """Minimal loopback replica of the Edge history/recordings routes.

    It deliberately serves NO digest metadata (no sha256/md5 listing fields and
    no hash headers), matching the current real Edge route that the sync client
    must handle without trusting size alone.  Six complete segments are exposed
    for one completed session.
    """

    TOKEN = "round3-sync-token-9a7c"
    DEVICE = "dev-sync-r3"
    SESSION = "d" * 32
    BUILD = "b" * 32

    def __init__(self):
        self.token = self.TOKEN
        self.device_id = self.DEVICE
        self.session_id = self.SESSION
        self.build_id = self.BUILD
        self.names = [f"{self.session_id}-{index:04d}.mcap" for index in range(6)]
        self.payloads = {name: self._payload(name, 480 + index * 53)
                         for index, name in enumerate(self.names)}
        self.requests: list[tuple[str, dict]] = []
        self.lock = threading.Lock()
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            server_version = "Round3SyncGateway/1"

            def log_message(self, fmt, *args):  # noqa: D401 - keep test output clean
                pass

            def _json(self, status: int, payload: dict) -> None:
                raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                try:
                    self.send_response(status)
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                    self.send_header("Content-Length", str(len(raw)))
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.wfile.write(raw)
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass

            def do_GET(self):  # noqa: N802 - http.server API
                parsed = urlsplit(self.path)
                path = parsed.path
                query = parse_qs(parsed.query)
                with outer.lock:
                    outer.requests.append((path, query))
                if self.headers.get("Authorization") != f"Bearer {outer.token}":
                    self._json(403, {"detail": "invalid token"})
                    return
                if path == "/api/v1/history/sessions":
                    items = [outer.session()]
                    if query.get("session_id") and outer.session_id not in query["session_id"]:
                        items = []
                    self._json(200, {"sessions": items, "total": len(items),
                                     "page": 1, "page_size": 20, "has_more": False})
                    return
                if path == "/api/v1/history/segments":
                    sid = (query.get("session_id") or [None])[0]
                    items = ([] if sid not in (None, outer.session_id)
                             else [outer.segment(index) for index in range(len(outer.names))])
                    self._json(200, {"segments": items, "total": len(items),
                                     "page": 1, "page_size": 100, "has_more": False})
                    return
                if path == "/api/v1/history/events":
                    self._json(200, {"events": [], "total": 0, "page": 1,
                                     "page_size": 500, "has_more": False})
                    return
                if path == "/api/v1/history/samples":
                    self._json(200, {"samples": [], "total": 0, "page": 1,
                                     "page_size": 1000, "has_more": False})
                    return
                if path.startswith("/api/v1/recordings/"):
                    name = unquote(path[len("/api/v1/recordings/"):])
                    with outer.lock:
                        payload = outer.payloads.get(name)
                    if payload is None:
                        self._json(404, {"detail": "找不到录制分段"})
                        return
                    start = 0
                    range_header = self.headers.get("Range")
                    if range_header:
                        match = re.fullmatch(r"bytes=(\d+)-", range_header.strip())
                        if not match:
                            self._json(416, {"detail": "unsupported range"})
                            return
                        start = int(match.group(1))
                        if start >= len(payload):
                            self.send_response(416)
                            self.send_header("Content-Range", f"bytes */{len(payload)}")
                            self.send_header("Content-Length", "0")
                            self.send_header("Connection", "close")
                            self.end_headers()
                            return
                    body = payload[start:]
                    try:
                        self.send_response(206 if start else 200)
                        self.send_header("Content-Type", "application/mcap")
                        self.send_header("Content-Length", str(len(body)))
                        self.send_header("Connection", "close")
                        if start:
                            self.send_header(
                                "Content-Range",
                                f"bytes {start}-{len(payload) - 1}/{len(payload)}")
                        self.end_headers()
                        self.wfile.write(body)
                    except (BrokenPipeError, ConnectionResetError, OSError):
                        pass
                    return
                self._json(404, {"detail": "not found"})

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.httpd.daemon_threads = True
        self.httpd.allow_reuse_address = True
        self.port = self.httpd.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.httpd.serve_forever,
                                       kwargs={"poll_interval": 0.02}, daemon=True)
        self.thread.start()

    @staticmethod
    def _payload(name: str, size: int) -> bytes:
        seed = hashlib.sha256(name.encode("utf-8")).digest()
        data = (seed * (size // len(seed) + 1))[:size]
        return b"MCAP0\r\n" + data[7:]

    def close(self) -> None:
        try:
            self.httpd.shutdown()
        finally:
            self.httpd.server_close()
            self.thread.join(timeout=5)

    def downloads(self) -> int:
        with self.lock:
            return sum(1 for path, _ in self.requests
                       if path.startswith("/api/v1/recordings/"))

    def session(self) -> dict:
        return {
            "session_id": self.session_id, "device_id": self.device_id,
            "device_name": "E18-sync-r3", "build_id": self.build_id,
            "index_digest": "idx-" + self.build_id,
            "started_at": 1_700_000_000_000, "stopped_at": 1_700_000_060_000,
            "reason": "用户停止", "status": "completed", "incomplete": False,
            "complete": True, "active": False, "unfinished": False,
            "folder": "/var/lib/smartcar/recordings", "origin": "manual",
            "samples": 6, "dropped": 0, "gaps": 0, "events": 0,
            "segment_count": len(self.names), "variables": [], "meta": {},
            "duration_ms": 60_000, "updated_at": 1_700_000_060_001,
        }

    def segment(self, index: int) -> dict:
        name = self.names[index]
        return {
            "session_id": self.session_id, "device_id": self.device_id,
            "build_id": self.build_id, "ordinal": index, "name": name,
            "started_at": 1_700_000_000_000 + index * 1000,
            "ended_at": 1_700_000_000_000 + index * 1000 + 900,
            "started_us": index * 1_000_000, "ended_us": index * 1_000_000 + 999,
            "size_bytes": len(self.payloads[name]), "samples": 1,
            "complete": True, "incomplete": False, "corrupt": False,
            "status": "complete", "error": "", "missing": False,
            "close_reason": "stopped", "indexed": True,
        }


class HistorySyncIntegrityRegressionTests(unittest.TestCase):
    """Round-3 finding 6: same-length tamper is caught without server digests."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="smartcar-r3-sync-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.destination = self.root / "archive"
        self.gateway = _SyncArchiveGateway()
        self.addCleanup(self.gateway.close)

    def make_sync(self) -> HistorySync:
        return HistorySync(
            self.gateway.base_url, device_id=self.gateway.device_id,
            destination=self.destination, token=self.gateway.token,
            allow_insecure_http=True, include_events=False,
            timeout=5.0, retries=1, backoff=0.0)

    def session_dir(self) -> Path:
        return (self.destination / self.gateway.device_id / "sessions"
                / self.gateway.session_id)

    def recordings_dir(self) -> Path:
        return self.session_dir() / "recordings"

    def manifest(self) -> dict:
        return json.loads((self.session_dir() / "manifest.json").read_text(encoding="utf-8"))

    @staticmethod
    def flat(report) -> list:
        return [segment for session in report.sessions for segment in session.segments]

    def test_same_length_tamper_without_digest_is_detected_and_repaired(self):
        first = self.make_sync().sync(save_report=False)
        self.assertTrue(first.ok, first.errors)
        flat = self.flat(first)
        self.assertEqual(len(flat), 6)
        self.assertEqual({segment.status for segment in flat}, {"downloaded"})
        for segment in flat:
            self.assertIs(segment.hash_verified, False)
            self.assertIs(segment.manifest_hash_verified, False)
            self.assertEqual(segment.hash_source, "none")
        self.assertEqual(first.integrity, {
            "segments": 6, "server_hash_verified": 0, "manifest_hash_verified": 0,
            "unverified_segments": 6, "skipped_without_digest": 0,
            "failed_segments": 0, "all_server_hash_verified": False,
            "all_digest_verified": False,
        })

        session_dir = self.session_dir()
        manifest = self.manifest()
        self.assertEqual(len(manifest["segments"]), 6)
        self.assertIsNone(manifest["samples"])
        self.assertIsNone(manifest["events"])
        self.assertEqual(manifest["integrity"], {
            "segments": 6, "server_hash_verified": 0, "manifest_hash_verified": 0,
            "unverified_segments": 6, "all_server_hash_verified": False,
            "all_digest_verified": False,
        })
        expected_sha = {}
        for entry in manifest["segments"]:
            data = (self.recordings_dir() / entry["name"]).read_bytes()
            expected_sha[entry["name"]] = hashlib.sha256(data).hexdigest()
            self.assertEqual(len(entry["sha256"]), 64)
            self.assertEqual(entry["sha256"], expected_sha[entry["name"]])
            self.assertIs(entry["hash_verified"], False)
            self.assertEqual(entry["hash_source"], "none")
        # Default sync is samples-off: no samples request, no samples.jsonl.
        self.assertFalse((session_dir / "samples.jsonl").exists())
        self.assertFalse(any(path.endswith("/history/samples")
                             for path, _ in self.gateway.requests))
        self.assertGreaterEqual(self.gateway.downloads(), 6)

        # ---- same-length tamper of one archived segment (no server digest) ----
        target = self.gateway.names[2]
        path = self.recordings_dir() / target
        original = path.read_bytes()
        tampered = original[:-1] + bytes([original[-1] ^ 0x01])
        self.assertEqual(len(tampered), len(original))
        self.assertNotEqual(tampered, original)
        path.write_bytes(tampered)
        downloads_before = self.gateway.downloads()

        second = self.make_sync().sync(save_report=False)
        self.assertTrue(second.ok, second.errors)
        self.assertEqual(second.counts()["segments"]["downloaded"], 1)
        self.assertEqual(second.counts()["segments"]["skipped"], 5)
        self.assertEqual(second.counts()["segments"]["failed"], 0)
        self.assertEqual(self.gateway.downloads() - downloads_before, 1)
        results = {segment.name: segment for segment in self.flat(second)}
        self.assertEqual(set(results), set(self.gateway.names))
        changed = results[target]
        self.assertEqual(changed.status, "downloaded")
        self.assertIs(changed.hash_verified, False)
        self.assertIs(changed.manifest_hash_verified, True)
        self.assertEqual(changed.hash_source, "manifest")
        for name in self.gateway.names:
            if name == target:
                continue
            skipped = results[name]
            self.assertEqual(skipped.status, "skipped", name)
            self.assertIs(skipped.hash_verified, False)
            self.assertIs(skipped.manifest_hash_verified, True)
            self.assertEqual(skipped.hash_source, "manifest")
        self.assertEqual(path.read_bytes(), original, "tampered bytes were not repaired")
        self.assertEqual(second.integrity, {
            "segments": 6, "server_hash_verified": 0, "manifest_hash_verified": 6,
            "unverified_segments": 0, "skipped_without_digest": 0,
            "failed_segments": 0, "all_server_hash_verified": False,
            "all_digest_verified": True,
        })
        manifest2 = self.manifest()
        for entry in manifest2["segments"]:
            self.assertEqual(entry["sha256"], expected_sha[entry["name"]])
            self.assertIs(entry["hash_verified"], False)
            self.assertEqual(entry["hash_source"], "manifest")
        self.assertEqual(manifest2["integrity"], {
            "segments": 6, "server_hash_verified": 0, "manifest_hash_verified": 6,
            "unverified_segments": 0, "all_server_hash_verified": False,
            "all_digest_verified": True,
        })

    def test_unverifiable_redownload_fails_without_part_and_recovers(self):
        first = self.make_sync().sync(save_report=False)
        self.assertTrue(first.ok, first.errors)
        target = self.gateway.names[2]
        path = self.recordings_dir() / target
        original = path.read_bytes()
        manifest_sha = hashlib.sha256(original).hexdigest()

        # Tamper both the archived copy and the gateway's same-length payload:
        # neither matches the local manifest baseline, and there is no server
        # digest to override it.
        path.write_bytes(original[:-1] + bytes([original[-1] ^ 0x01]))
        bad_remote = bytes(byte ^ 0xA5 for byte in original)
        self.assertEqual(len(bad_remote), len(original))
        self.gateway.payloads[target] = bad_remote

        second = self.make_sync().sync(save_report=False)
        self.assertFalse(second.ok)
        self.assertEqual(second.counts()["segments"]["downloaded"], 0)
        self.assertEqual(second.counts()["segments"]["skipped"], 5)
        self.assertEqual(second.counts()["segments"]["failed"], 1)
        segment_errors = [entry for entry in second.errors
                          if entry.get("scope") == "segment"]
        self.assertEqual(len(segment_errors), 1, second.errors)
        self.assertEqual(segment_errors[0]["type"], "HistorySyncIntegrityError")
        self.assertEqual(segment_errors[0]["segment"], target)
        self.assertEqual(segment_errors[0]["session_id"], self.gateway.session_id)
        self.assertEqual(second.integrity["failed_segments"], 1)
        self.assertEqual(second.integrity["segments"], 5)
        self.assertFalse(second.integrity["all_digest_verified"])
        self.assertFalse(second.integrity["all_server_hash_verified"])
        self.assertEqual(second.sessions[0].status, "partial")
        # No partial download artefact and the old manifest digest survive.
        self.assertEqual(list(self.recordings_dir().glob("*.part")), [])
        kept = {entry["name"]: entry for entry in self.manifest()["segments"]}
        self.assertEqual(kept[target]["sha256"], manifest_sha)
        self.assertIs(kept[target]["hash_verified"], False)
        self.assertEqual(kept[target]["hash_source"], "none")

        # Restore the original gateway payload; a later sync repairs the file
        # against the surviving manifest baseline.
        self.gateway.payloads[target] = original
        third = self.make_sync().sync(save_report=False)
        self.assertTrue(third.ok, third.errors)
        self.assertEqual(third.counts()["segments"]["downloaded"], 1)
        self.assertEqual(third.counts()["segments"]["skipped"], 5)
        self.assertEqual(third.counts()["segments"]["failed"], 0)
        repaired = {segment.name: segment for segment in self.flat(third)}[target]
        self.assertEqual(repaired.status, "downloaded")
        self.assertEqual(repaired.hash_source, "manifest")
        self.assertIs(repaired.manifest_hash_verified, True)
        self.assertEqual(path.read_bytes(), original)
        self.assertEqual(third.integrity["manifest_hash_verified"], 6)
        self.assertEqual(third.integrity["unverified_segments"], 0)
        self.assertFalse(third.integrity["all_server_hash_verified"])
        self.assertTrue(third.integrity["all_digest_verified"])


# ---------------------------------------------------------------------------
# 7. E2E harness recording ownership: ambiguous start / other client's recording
# ---------------------------------------------------------------------------


E2E_KEY = "edge-e2e-r3"
E2E_SESSION = "mcu-session-e2e-r3"
E2E_RECORDING = "recording-owned-r3"
E2E_BASELINE = "recording-baseline-r3"


def _ready_e2e_device(*, key=E2E_KEY, session=E2E_SESSION) -> dict:
    return {
        "device_id": key, "name": "远端车", "online": True, "transport": "remote",
        "build_id": "b" * 32, "session_id": session,
        "active_index": "idx-e2e-r3", "edge_revision": 3,
        "link_state": "online", "sample_state": "fresh", "source": "remote",
    }


def _e2e_workspace(recording: dict, *, selected=E2E_KEY) -> dict:
    return {
        "type": "snapshot", "revision": 7, "selected": selected,
        "recording": dict(recording), "schemes": {},
    }


class _FakeResponse:
    def __init__(self, status: int, payload):
        self.status_code = status
        self._payload = payload
        self.text = json.dumps(payload, ensure_ascii=False)

    def json(self):
        if isinstance(self._payload, BaseException):
            raise self._payload
        return copy.deepcopy(self._payload)


class _ScriptedHost:
    """Tiny TestClient stand-in for the E2E harness runtime helpers."""

    def __init__(self, *, workspace, devices, observation_workspace=None,
                 post_error: BaseException | None = None):
        self.workspace = workspace
        self.devices = devices
        self.observation_workspace = observation_workspace
        self.post_error = post_error
        self.calls: list[tuple] = []
        self.posts: list[dict] = []
        self.post_attempted = False

    def request(self, method, path, params=None, json=None):
        self.calls.append((method, path, copy.deepcopy(params), copy.deepcopy(json)))
        if method == "GET" and path == "/api/v1/workspace":
            payload = self.workspace
            if self.post_attempted and self.observation_workspace is not None:
                payload = self.observation_workspace
            return _FakeResponse(200, payload)
        if method == "GET" and path == "/api/v1/devices":
            return _FakeResponse(200, self.devices)
        if method == "POST" and path == "/api/v1/workspace":
            self.posts.append(copy.deepcopy(json))
            self.post_attempted = True
            if self.post_error is not None:
                raise self.post_error
            return _FakeResponse(200, {"ok": True})
        return _FakeResponse(404, {"detail": "not found"})


class E2ERecordingOwnershipRegressionTests(unittest.TestCase):
    """Round-3 finding 7: never auto-stop a recording this run cannot own."""

    def test_start_failure_classification_only_treats_4xx_as_definite_rejection(self):
        for status in (400, 401, 403, 404, 409, 422, 429, 499):
            with self.subTest(status=status):
                self.assertFalse(E2E.start_failure_is_ambiguous(status))
        for status in (None, True, False, 0, 100, 200, 204, 302, 500, 502, 503, 599,
                       -1, "422", 422.0):
            with self.subTest(status=status):
                self.assertTrue(E2E.start_failure_is_ambiguous(status))

    def test_record_start_claim_requires_confirmed_new_owned_session(self):
        answer = {"active": True, "session_id": "recording-new-r3",
                  "device_id": E2E_KEY}

        def claim_with(changes=None, **overrides):
            params = dict(device_key=E2E_KEY, device_session=E2E_SESSION,
                          client_id=E2E.CLIENT_ID, request_id="req-owned-r3",
                          baseline_session=E2E_BASELINE)
            params.update(overrides)
            return E2E.record_start_claim({**answer, **(changes or {})}, **params)

        claim = claim_with()
        self.assertEqual(claim, {
            "version": 1, "confirmed_active": True,
            "client_id": E2E.CLIENT_ID, "request_id": "req-owned-r3",
            "host_device_id": E2E_KEY, "device_session_id": E2E_SESSION,
            "recording_session_id": "recording-new-r3",
            "baseline_session_id": E2E_BASELINE,
        })
        # Missing device_id on the answer is allowed; explicit None as baseline
        # means there was no baseline recording.
        self.assertIsNotNone(claim_with({"device_id": None}))
        self.assertIsNotNone(claim_with(baseline_session=None))

        self.assertIsNone(E2E.record_start_claim(None, **{
            "device_key": E2E_KEY, "device_session": E2E_SESSION,
            "client_id": E2E.CLIENT_ID, "request_id": "r", "baseline_session": None}))
        self.assertIsNone(claim_with({"active": False}))
        self.assertIsNone(claim_with({"active": 1}))
        self.assertIsNone(claim_with({"session_id": None}))
        self.assertIsNone(claim_with({"session_id": ""}))
        self.assertIsNone(claim_with({"session_id": E2E_BASELINE}))
        self.assertIsNone(claim_with({"device_id": "some-other-host-key"}))
        self.assertIsNone(claim_with(request_id=""))
        self.assertIsNone(claim_with(client_id=None))
        self.assertIsNone(claim_with(device_session=""))
        self.assertIsNone(claim_with(device_key=None))

    def test_stop_verdict_only_allows_this_runs_current_recording(self):
        claim = E2E.record_start_claim(
            {"active": True, "session_id": E2E_RECORDING, "device_id": E2E_KEY},
            device_key=E2E_KEY, device_session=E2E_SESSION,
            client_id=E2E.CLIENT_ID, request_id="req-owned-r3",
            baseline_session=E2E_BASELINE)
        self.assertIsNotNone(claim)
        good_ws = _e2e_workspace({
            "active": True, "session_id": E2E_RECORDING,
            # Edge-local recorder device id differs from the Host key; it must
            # only be reported as evidence, never compared to the Host key.
            "device_id": "serial-edge-local"})
        verdict = E2E.recording_stop_verdict(
            claim, good_ws, [_ready_e2e_device()], E2E_KEY)
        self.assertEqual(verdict["decision"], "stop")
        self.assertIs(verdict["allowed"], True)
        self.assertEqual(verdict["code"], "owned_current_recording")
        self.assertEqual(verdict["expected_recording_session_id"], E2E_RECORDING)
        self.assertEqual(verdict["expected_device_session_id"], E2E_SESSION)
        self.assertEqual(verdict["observed_recording_session_id"], E2E_RECORDING)
        self.assertEqual(verdict["observed_device_session_id"], E2E_SESSION)
        self.assertEqual(verdict["observed_recording_device_id"], "serial-edge-local")

        # Another client replaced the recording between start and cleanup: the
        # harness must refuse and send no record_stop.
        other_ws = _e2e_workspace({
            "active": True, "session_id": "other-clients-recording",
            "device_id": "serial-edge-local"})
        replaced = E2E.recording_stop_verdict(
            claim, other_ws, [_ready_e2e_device()], E2E_KEY)
        self.assertEqual(replaced["decision"], "refused")
        self.assertIs(replaced["allowed"], False)
        self.assertEqual(replaced["code"], "recording_replaced")
        self.assertEqual(replaced["observed_recording_session_id"],
                         "other-clients-recording")

        # No confirmed ownership at all (lost/ambiguous start) is refused.
        unowned = E2E.recording_stop_verdict(
            None, good_ws, [_ready_e2e_device()], E2E_KEY)
        self.assertEqual((unowned["decision"], unowned["allowed"], unowned["code"]),
                         ("refused", False, "unowned"))

        forged = {**claim, "client_id": "another-client"}
        origin = E2E.recording_stop_verdict(
            forged, good_ws, [_ready_e2e_device()], E2E_KEY)
        self.assertEqual((origin["decision"], origin["code"]),
                         ("refused", "claim_originator_mismatch"))
        other_target = E2E.recording_stop_verdict(
            claim, good_ws, [_ready_e2e_device()], "edge-other")
        self.assertEqual((other_target["decision"], other_target["code"]),
                         ("refused", "claim_device_mismatch"))

        # Device/MCU session changed -> the old ownership is no longer valid.
        changed = E2E.recording_stop_verdict(
            claim, good_ws,
            [_ready_e2e_device(session="mcu-session-changed")], E2E_KEY)
        self.assertEqual((changed["decision"], changed["allowed"], changed["code"]),
                         ("refused", False, "device_session_changed"))

        # Already stopped is a harmless noop, not a second stop.
        inactive = E2E.recording_stop_verdict(
            claim, _e2e_workspace({"active": False, "session_id": E2E_RECORDING}),
            [_ready_e2e_device()], E2E_KEY)
        self.assertEqual((inactive["decision"], inactive["allowed"], inactive["code"]),
                         ("noop", False, "not_active"))

    def test_stop_owned_recording_refuses_replaced_recording_without_posting(self):
        claim = E2E.record_start_claim(
            {"active": True, "session_id": E2E_RECORDING, "device_id": E2E_KEY},
            device_key=E2E_KEY, device_session=E2E_SESSION,
            client_id=E2E.CLIENT_ID, request_id="req-owned-r3",
            baseline_session=E2E_BASELINE)
        self.assertIsNotNone(claim)
        other_ws = _e2e_workspace({
            "active": True, "session_id": "other-clients-recording",
            "device_id": "serial-edge-local"})
        client = _ScriptedHost(workspace=other_ws, devices=[_ready_e2e_device()])
        target: dict = {}
        with self.assertRaises(E2E.HarnessFailure):
            E2E._stop_owned_recording(E2E.RunState(), client, E2E_KEY, claim,
                                      target, phase="record_stop")
        self.assertEqual(client.posts, [], "record_stop was sent for another client's recording")
        self.assertFalse(target["record_stop_attempted"])
        self.assertFalse(target["record_stopped"])
        self.assertEqual(target["record_cleanup"]["decision"], "refused")
        self.assertIs(target["record_cleanup"]["allowed"], False)
        self.assertEqual(target["record_cleanup"]["code"], "recording_replaced")

    def test_run_short_record_preflight_refuses_existing_other_recording(self):
        other = _e2e_workspace({
            "active": True, "session_id": "other-clients-recording",
            "device_id": "serial-edge-local"})
        client = _ScriptedHost(workspace=other, devices=[_ready_e2e_device()])
        state = E2E.RunState()
        summary = {"checks": {}, "cleanup": {}}
        with self.assertRaises(E2E.HarnessFailure):
            E2E._run_short_record(state, client, E2E_KEY, _ready_e2e_device(),
                                  ["k" * 32, "v" * 32], 0.05, 0.1, summary)
        self.assertEqual(client.posts, [], "preflight must not POST record_start/stop")
        self.assertEqual(state.phase, "record_preflight")
        self.assertFalse(any((body or {}).get("action") == "record_stop"
                             for body in client.posts))

    def test_lost_start_response_never_stops_new_active_recording(self):
        baseline = {"active": False, "session_id": E2E_BASELINE,
                    "device_id": "serial-edge-local"}
        # After the lost response Edge is active with a new recording session;
        # it cannot be bound to this run, so it must be observed and left alone.
        observation = {"active": True, "session_id": "other-clients-recording",
                       "device_id": "serial-edge-local"}
        client = _ScriptedHost(
            workspace=_e2e_workspace(baseline), devices=[_ready_e2e_device()],
            observation_workspace=_e2e_workspace(observation),
            post_error=TimeoutError("simulated lost record_start response"))
        state = E2E.RunState()
        summary = {"checks": {}, "cleanup": {}}
        with self.assertRaises(E2E.HarnessFailure):
            E2E._run_short_record(state, client, E2E_KEY, _ready_e2e_device(),
                                  ["k" * 32, "v" * 32], 0.05, 0.1, summary)

        actions = [body.get("action") for body in client.posts if isinstance(body, dict)]
        self.assertEqual(actions, ["record_start"],
                         "only record_start may be posted after an ambiguous start")
        self.assertNotIn("record_stop", actions)
        cleanup = summary["cleanup"]
        self.assertIs(cleanup["ambiguous_record_start"], True)
        self.assertIs(cleanup["record_stop_attempted"], False)
        self.assertIs(cleanup["record_stopped"], False)
        verdict = cleanup["record_cleanup"]
        self.assertEqual(verdict["decision"], "refused")
        self.assertIs(verdict["allowed"], False)
        self.assertEqual(verdict["code"], "unowned_ambiguous_start")
        observation_block = verdict["observation"]
        self.assertIs(observation_block["readable"], True)
        self.assertEqual(observation_block["baseline_recording_session_id"],
                         E2E_BASELINE)
        self.assertIs(observation_block["new_active_recording_observed"], True)
        self.assertEqual(observation_block["recording"]["session_id"],
                         "other-clients-recording")


if __name__ == "__main__":
    unittest.main()
