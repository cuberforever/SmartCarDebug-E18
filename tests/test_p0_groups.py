"""P0 regressions: shared schemes, subscription groups, migration and portability.

The tests drive the real FastAPI app with ``TestClient`` against temporary data
directories (Host/Edge demo devices), so no real COM port, Edge or Host on port
8765 is touched.  They assert the behaviour the VS Code plugin/Codex needs:

* scheme create/load/rename/delete/copy and export/import (groups+logs+vofa),
* atomic ``groups_apply`` with 1 ms + 5 ms merge and fallback,
* ``base_groups_revision`` conflicts and full rollback on invalid input,
* rejection of retired group migration requests.

All tests below assert the intended behaviour and are expected to pass; the
former defects covered here are kept as regression tests.
"""

from __future__ import annotations

import asyncio
import itertools
import json
import sys
import tempfile
import threading
import time
import unittest
import warnings
from pathlib import Path

warnings.filterwarnings("ignore", message=r"Using `httpx` with `starlette\.testclient` is deprecated.*")
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "gateway") not in sys.path:
    sys.path.insert(0, str(ROOT / "gateway"))

from smartcar_debug.app import create_app  # noqa: E402
from smartcar_debug.index import digest  # noqa: E402
from smartcar_debug.log_index import file_key  # noqa: E402
from smartcar_debug.mock import MockTransport, demo_index  # noqa: E402
from smartcar_debug.settings import Settings  # noqa: E402
from smartcar_debug.store import Store  # noqa: E402

DEMO_LOG_SITE = f"{file_key('demo.c')}:1"


def wait_for(predicate, timeout=3.0, interval=0.05):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(interval)
    return predicate()


def create_gateway(testcase, *, mode="host", data_dir=None, **settings):
    """Create an app + entered TestClient and register cleanup on ``testcase``."""

    if data_dir is None:
        temp = tempfile.TemporaryDirectory()
        testcase.addCleanup(temp.cleanup)
        data_dir = Path(temp.name) / mode
    options = dict(mode=mode, data_dir=Path(data_dir), demo=True,
                   edge_id="edge-test" if mode == "edge" else "")
    options.update(settings)
    app = create_app(Settings(**options))
    client = TestClient(app, raise_server_exceptions=False)
    client.__enter__()
    testcase.addCleanup(client.__exit__, None, None, None)
    return app, client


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

    # ------------------------------------------------------------------ helpers
    def snapshot(self):
        response = self.client.get("/api/v1/workspace")
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def session(self, device_id=None):
        return self.bench.devices[device_id or self.device_id].backend.session

    def change(self, **command):
        snapshot = self.snapshot()
        device_id = command.get("device_id") or self.device_id
        body = dict(
            request_id=f"req-{next(self._counter)}",
            client_id="p0-tests",
            base_revision=snapshot["revision"],
            device_id=device_id,
            session_id=self.session(device_id),
        )
        body.update(command)
        return self.client.post("/api/v1/workspace", json=body)

    def change_for(self, device_id, **command):
        return self.change(device_id=device_id, session_id=self.session(device_id), **command)

    def ok_change(self, **command):
        response = self.change(**command)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def assert_error(self, response, status, contains=None):
        self.assertEqual(response.status_code, status, response.text)
        if contains:
            body = response.json()
            self.assertIn(contains, json.dumps(body, ensure_ascii=False))

    def activate(self, name):
        self.ok_change(action="scheme_create", name=name)
        return self.ok_change(action="scheme_load", name=name)

    def group(self, group_id, name, variables, *, enabled=True, build_id=None,
              log_sites=(), period=100, alarm=False):
        return {
            "id": group_id,
            "name": name,
            "enabled": enabled,
            "build_id": self.build_id if build_id is None else build_id,
            "variables": dict(variables),
            "log_sites": list(log_sites),
            "log_period_ms": period,
            "log_alarm": alarm,
        }

    def apply(self, groups, **extra):
        extra.setdefault("base_groups_revision", self.snapshot()["groups_revision"])
        return self.change(action="groups_apply", groups=groups, **extra)

    def ok_apply(self, groups, **extra):
        response = self.apply(groups, **extra)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def current(self, device_id=None):
        backend = self.bench.devices[device_id or self.device_id].backend
        return {key: period for key, (_, period) in backend.current.items()}

    def demand(self, device_id=None):
        response = self.client.get("/api/v1/demand", params={
            "device_id": device_id or self.device_id})
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def scheme_groups(self, snapshot, scheme, device_id=None):
        return snapshot["schemes"][scheme].get("groups", {}).get(device_id or self.device_id, [])

    def add_custom_device(self, name, keep=("a",)):
        base = demo_index(name)
        rows = [row for row in base["variables"] if row["name"] in keep]
        document = {key: value for key, value in base.items() if key != "digest"}
        document["variables"] = rows
        index = dict(document, digest=digest(document))
        device_key = f"custom-{name}"
        self.bench.add_device(device_key, name, MockTransport(index), index)
        return device_key, index


class SchemeCrudTests(GatewayCase):
    def test_create_load_rename_delete(self):
        created = self.ok_change(action="scheme_create", name="日常调试")
        scheme = created["schemes"]["日常调试"]
        self.assertTrue(scheme["id"].startswith("sch_"))
        self.assertEqual(set(scheme), {"id", "name", "groups", "watch", "plots",
                                       "favorites", "vofa"})
        self.assertEqual(scheme["groups"], {})
        self.assertEqual(scheme["vofa"]["wave"]["port"], 9871)
        self.assertEqual(scheme["vofa"]["log"]["port"], 9872)
        # scheme_create only stores a definition; it must not activate itself.
        self.assertIsNone(created.get("active_scheme"))
        info = created["device_schemes"][self.device_id]
        self.assertEqual(info["names"], ["日常调试"])
        self.assertIsNone(info["active"])
        self.assertEqual(info["groups"], [])
        self.assertEqual(info["unmatched"], {"variables": [], "log_sites": []})

        # Duplicate name is a conflict that returns a usable snapshot.
        duplicate = self.change(action="scheme_create", name="日常调试")
        self.assert_error(duplicate, 409, "方案已存在")
        self.assertEqual(list(duplicate.json()["snapshot"]["schemes"]), ["日常调试"])

        for bad_name in ("", " " + "名" * 65):
            self.assert_error(self.change(action="scheme_create", name=bad_name), 422)

        loaded = self.ok_change(action="scheme_load", name="日常调试")
        self.assertEqual(loaded["active_scheme"], "日常调试")
        info = loaded["device_schemes"][self.device_id]
        self.assertEqual(info["active"], "日常调试")
        self.assertEqual(info["active_id"], scheme["id"])

        self.assert_error(self.change(action="scheme_load", name="不存在"), 422, "找不到方案")

    def test_scheme_load_by_scheme_id_only(self):
        snapshot = self.ok_change(action="scheme_create", name="按ID加载")
        scheme_id = snapshot["schemes"]["按ID加载"]["id"]
        loaded = self.ok_change(action="scheme_load", scheme_id=scheme_id)
        self.assertEqual(loaded["active_scheme"], "按ID加载")
        self.assertEqual(loaded["device_schemes"][self.device_id]["active_id"], scheme_id)

    def test_rename_keeps_payload_and_tracks_active_scheme(self):
        first = self.ok_change(action="scheme_create", name="A")["schemes"]["A"]
        self.ok_change(action="scheme_create", name="B")
        self.ok_change(action="scheme_load", name="A")
        self.ok_apply([self.group("g-a", "A组", {self.key: 3})])

        response = self.change(action="scheme_rename", name="A2", scheme_id=first["id"])
        snapshot = response.json()
        self.assertEqual(response.status_code, 200, response.text)
        self.assertIn("A2", snapshot["schemes"])
        self.assertNotIn("A", snapshot["schemes"])
        self.assertEqual(snapshot["active_scheme"], "A2")
        self.assertEqual(self.scheme_groups(snapshot, "A2")[0]["id"], "g-a")
        self.assertEqual(snapshot["device_schemes"][self.device_id]["names"], ["A2", "B"])

        self.assert_error(self.change(action="scheme_rename", name="B", scheme_id=first["id"]), 409,
                          "方案名已存在")
        self.assert_error(self.change(action="scheme_rename", name="X", scheme_id="sch_missing"), 422,
                          "找不到方案")

        deleted = self.ok_change(action="scheme_delete", name="A2")
        self.assertNotIn("A2", deleted["schemes"])
        self.assertIsNone(deleted.get("active_scheme"))
        self.assertIn("B", deleted["schemes"])
        self.assertEqual(deleted["device_schemes"][self.device_id]["groups"], [])
        self.assert_error(self.change(action="scheme_delete", name="A2"), 422, "找不到方案")


class SchemeCopyTests(GatewayCase):
    def test_copy_carries_groups_logs_vofa_with_new_ids(self):
        self.activate("Source")
        self.ok_apply([
            self.group("g-fast", "速度环", {self.key: 1}, log_sites=[DEMO_LOG_SITE],
                       period=50, alarm=True),
            self.group("g-slow", "转向", {self.key: 5, self.key2: 20}),
        ])
        self.ok_change(action="vofa_save", scheme_id="Source", wave={
            "keys": [self.key], "port": 9871, "period_ms": 20})
        logs_response = self.client.post("/api/v1/logs", json={
            "device_id": self.device_id, "session_id": self.session(),
            "client_id": "p0-tests", "action": "select", "sites": [1],
            "period_ms": 60, "alarm": True, "persistent": True, "scheme": "Source",
        })
        if logs_response.status_code == 404:  # SMARTCAR_LOGS=0
            self.skipTest("LOG service disabled")
        self.assertEqual(logs_response.status_code, 409, logs_response.text)
        self.assertIn("共享分组", logs_response.json()["detail"])

        before = self.snapshot()
        source = before["schemes"]["Source"]
        self.assertEqual([group["id"] for group in self.scheme_groups(before, "Source")],
                         ["g-fast", "g-slow"])
        self.assertNotIn("logs", source)
        self.assertEqual(source["vofa"]["wave"]["keys"], [self.key])
        current_before = self.current()

        response = self.change(action="scheme_copy", name="Copy", source="Source")
        snapshot = response.json()
        self.assertEqual(response.status_code, 200, response.text)
        copy = snapshot["schemes"]["Copy"]
        self.assertNotEqual(copy["id"], source["id"])
        copied_groups = self.scheme_groups(snapshot, "Copy")
        self.assertEqual([group["name"] for group in copied_groups], ["速度环", "转向"])
        self.assertEqual([group["variables"] for group in copied_groups],
                         [group["variables"] for group in self.scheme_groups(before, "Source")])
        self.assertEqual([group["log_sites"] for group in copied_groups],
                         [group["log_sites"] for group in self.scheme_groups(before, "Source")])
        self.assertNotIn("g-fast", [group["id"] for group in copied_groups])
        self.assertNotIn("g-slow", [group["id"] for group in copied_groups])
        self.assertNotIn("logs", copy)
        self.assertEqual(copy["vofa"], source["vofa"])
        self.assertEqual(copy["watch"], source["watch"])
        self.assertEqual(copy["plots"], source["plots"])
        self.assertEqual(copy["favorites"], source["favorites"])
        # Copy must not change the live scheme or touch the MCU demand.
        self.assertEqual(snapshot["active_scheme"], "Source")
        self.assertEqual(self.current(), current_before)

        self.assert_error(self.change(action="scheme_copy", name="Copy", source="Source"), 409,
                          "方案已存在")
        self.assert_error(self.change(action="scheme_copy", name="NoSource"), 422, "需要 source")
        self.assert_error(self.change(action="scheme_copy", name="Missing", source="None"), 422,
                          "找不到要复制的方案")

    def test_copy_from_alias_is_equivalent(self):
        self.activate("Base")
        self.ok_apply([self.group("g1", "G1", {self.key: 4})])
        response = self.change(action="scheme_copy", name="AliasCopy", copy_from="Base")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual([group["variables"] for group in
                          self.scheme_groups(response.json(), "AliasCopy")], [{self.key: 4}])


class SchemePortabilityTests(GatewayCase):
    def export(self, **params):
        response = self.client.get("/api/v1/schemes/export", params=params)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def test_export_has_no_addresses_and_import_remaps_to_target_device(self):
        self.activate("便携")
        self.ok_apply([
            self.group("g1", "速度环", {self.key: 2, self.key2: 7}, log_sites=[DEMO_LOG_SITE]),
        ])
        document = self.export(scheme_id="便携")
        self.assertEqual(document["format"], "smartcar-scheme")
        self.assertEqual(document["version"], 1)
        self.assertEqual(document["scheme"]["name"], "便携")
        text = json.dumps(document, ensure_ascii=False)
        self.assertNotIn("address", text)
        self.assertNotIn("0x2000", text)
        by_name = self.export(name="便携")
        self.assertEqual(by_name["scheme"]["name"], "便携")
        self.assert_error(self.client.get("/api/v1/schemes/export"), 404, "找不到方案")

        imported = self.client.post("/api/v1/schemes/import", json={
            "document": document, "name": "导入", "target_device_id": self.device_id})
        self.assertEqual(imported.status_code, 200, imported.text)
        payload = imported.json()
        current_before = self.current()
        report = payload["import_report"]
        self.assertEqual(report["scheme"], "导入")
        self.assertEqual(report["target_device_id"], self.device_id)
        self.assertEqual(report["unmatched"], {self.device_id: {"variables": [], "log_sites": []}})
        snapshot = payload["snapshot"]
        target = snapshot["schemes"]["导入"]
        self.assertNotEqual(target["id"], document["scheme"]["id"])
        self.assertEqual(list(target["groups"]), [self.device_id])
        imported_group = target["groups"][self.device_id][0]
        self.assertEqual(imported_group["build_id"], self.build_id)
        self.assertEqual(imported_group["variables"], {self.key: 2, self.key2: 7})
        self.assertNotIn(imported_group["id"], [group["id"] for group in
                                                self.scheme_groups(self.snapshot(), "便携")])
        # Importing a definition must not rewrite device addresses, demand or flash.
        self.assertEqual(self.current(), current_before)
        self.assertEqual(int(self.bench.devices[self.device_id].backend.counters.get("WRITE", 0)), 0)

        self.assertEqual(self.client.post("/api/v1/schemes/import", json={
            "document": document, "name": "导入", "target_device_id": self.device_id}).status_code, 409)

    def test_import_without_target_keeps_device_mapping(self):
        self.activate("原始")
        self.ok_apply([self.group("g1", "G1", {self.key: 5})])
        document = self.export(scheme_id="原始")
        response = self.client.post("/api/v1/schemes/import", json={
            "document": document, "name": "保留"})
        self.assertEqual(response.status_code, 200, response.text)
        snapshot = response.json()["snapshot"]
        self.assertIn(self.device_id, snapshot["schemes"]["保留"]["groups"])

    def test_import_reports_unmatched_variables_and_log_sites(self):
        self.activate("源方案")
        self.ok_apply([self.group("g1", "跨设备", {self.key: 1, self.key2: 5},
                                  log_sites=["999:7"])])
        document = self.export(scheme_id="源方案")
        custom_key, custom_index = self.add_custom_device("target", keep=("a",))
        response = self.client.post("/api/v1/schemes/import", json={
            "document": document, "name": "跨设备导入", "target_device_id": custom_key})
        self.assertEqual(response.status_code, 200, response.text)
        report = response.json()["import_report"]
        self.assertEqual(report["unmatched"][custom_key],
                         {"variables": [self.key2], "log_sites": ["999:7"]})
        group = response.json()["snapshot"]["schemes"]["跨设备导入"]["groups"][custom_key][0]
        self.assertEqual(group["build_id"], custom_index["build_id"])
        self.assertEqual(self.bench.devices[custom_key].backend.current, {})

    def test_import_rejects_bad_documents(self):
        self.activate("S")
        self.assert_error(self.client.post("/api/v1/schemes/import", json={
            "document": {"format": "other", "version": 1, "scheme": {}}}), 422,
            "不是 SmartCar 方案文档")
        self.assert_error(self.client.post("/api/v1/schemes/import", json={
            "document": {"format": "smartcar-scheme", "version": 2, "scheme": {}}}), 422,
            "版本不受支持")
        self.assert_error(self.client.post("/api/v1/schemes/import", json={
            "document": {"format": "smartcar-scheme", "version": 1}}), 422, "缺少 scheme")
        invalid_group = {"format": "smartcar-scheme", "version": 1, "scheme": {
            "name": "坏组", "groups": {self.device_id: [{"name": "", "variables": {}}]}}}
        self.assert_error(self.client.post("/api/v1/schemes/import", json={
            "document": invalid_group, "name": "坏组"}), 422)

    def _document_with_groups(self, name, count):
        groups = [self.group(f"g{i:02d}", f"组{i}", {self.key: 1 + (i % 5)})
                  for i in range(count)]
        return {"format": "smartcar-scheme", "version": 1,
                "scheme": {"name": name, "groups": {self.device_id: groups}}}

    def test_import_enforces_32_group_limit_per_device_atomically(self):
        self.activate("组数源")
        self.ok_apply([self.group("g-base", "基线", {self.key: 3})])
        before = self.snapshot()
        rejected = [
            ("target-33", {"name": "目标33组", "target_device_id": self.device_id,
                           "document": self._document_with_groups("目标33组", 33)}),
            ("mapping-33", {"name": "映射33组",
                            "document": self._document_with_groups("映射33组", 33)}),
        ]
        for label, body in rejected:
            response = self.client.post("/api/v1/schemes/import", json=body)
            self.assert_error(response, 422, "32")
            after = self.snapshot()
            self.assertEqual(after["revision"], before["revision"], label)
            self.assertEqual(after["groups_revision"], before["groups_revision"], label)
            self.assertEqual(after["schemes"], before["schemes"], label)
            self.assertNotIn(body["name"], after["schemes"], label)
            self.assertEqual(self.current(), {self.key: 3}, label)

        accepted = [
            ("目标32组", {"name": "目标32组", "target_device_id": self.device_id,
                         "document": self._document_with_groups("目标32组", 32)}),
            ("映射32组", {"name": "映射32组",
                         "document": self._document_with_groups("映射32组", 32)}),
        ]
        for name, body in accepted:
            response = self.client.post("/api/v1/schemes/import", json=body)
            self.assertEqual(response.status_code, 200, response.text)
            snapshot = response.json()["snapshot"]
            self.assertEqual(len(snapshot["schemes"][name]["groups"][self.device_id]), 32, name)
        self.assertEqual(self.current(), {self.key: 3}, "导入不得改写设备当前采样")

    def test_concurrent_import_and_groups_apply_both_survive(self):
        """Regression: import and workspace updates share ``bench.lock``.

        Start a groups_apply that waits inside device.configure while holding the
        workspace lock, then submit an import.  The import must wait for the
        group update to commit and then commit on top of it; both changes must be
        present in the final workspace with consistent revisions.
        """

        self.activate("并发")
        self.ok_apply([self.group("g-base", "基线", {self.key: 9})])
        backend = self.bench.devices[self.device_id].backend
        original_configure = backend.configure
        entered, release = threading.Event(), threading.Event()
        state = {"block": True}

        async def gated_configure(desired):
            if state["block"]:
                state["block"] = False
                entered.set()
                while not release.is_set():
                    await asyncio.sleep(0.005)
            return original_configure(desired)

        backend.configure = gated_configure
        try:
            snapshot = self.snapshot()
            race_body = dict(
                request_id="race-groups", client_id="p0-tests",
                base_revision=snapshot["revision"], device_id=self.device_id,
                session_id=self.session(), action="groups_apply",
                base_groups_revision=snapshot["groups_revision"],
                groups=[self.group("g-race", "竞态组", {self.key: 3})])
            document = self._document_with_groups("并发导入", 1)
            document["scheme"]["groups"][self.device_id][0]["id"] = "g-import"
            outcomes = {}
            finished = {"import": threading.Event(), "groups": threading.Event()}

            def post_workspace():
                try:
                    outcomes["groups"] = self.client.post("/api/v1/workspace", json=race_body)
                finally:
                    finished["groups"].set()

            def post_import():
                try:
                    outcomes["import"] = self.client.post("/api/v1/schemes/import", json={
                        "document": document, "name": "并发导入"})
                finally:
                    finished["import"].set()

            groups_thread = threading.Thread(target=post_workspace)
            import_thread = threading.Thread(target=post_import)
            groups_thread.start()
            self.assertTrue(entered.wait(5.0), "groups_apply 未进入设备 configure")
            import_thread.start()
            # With the shared lock the import must wait for groups_apply to
            # release it; without it, the import would commit the old config
            # while groups_apply is still awaiting the device.
            self.assertFalse(finished["import"].wait(0.3),
                             "并发导入未等待 groups_apply 持有的工作区锁")
            release.set()
            groups_thread.join(10)
            import_thread.join(10)
            self.assertFalse(groups_thread.is_alive(), "groups_apply 线程未退出")
            self.assertFalse(import_thread.is_alive(), "import 线程未退出")
            race_response, import_response = outcomes["groups"], outcomes["import"]
            self.assertEqual(race_response.status_code, 200, race_response.text)
            self.assertEqual(import_response.status_code, 200, import_response.text)
        finally:
            release.set()
            backend.configure = original_configure

        race_snapshot = race_response.json()
        imported_snapshot = import_response.json()["snapshot"]
        final = self.snapshot()
        self.assertEqual(final["active_scheme"], "并发")
        self.assertIn("并发导入", final["schemes"])
        self.assertEqual([group["id"] for group in self.scheme_groups(final, "并发")], ["g-race"])
        imported_groups = self.scheme_groups(final, "并发导入")
        self.assertEqual(len(imported_groups), 1)
        self.assertEqual(imported_groups[0]["variables"], {self.key: 1})
        self.assertEqual(final["revision"], max(race_snapshot["revision"],
                                                imported_snapshot["revision"]))
        self.assertEqual(final["revision"], imported_snapshot["revision"],
                         "串行化后的导入应在组更新之后提交")
        self.assertEqual(final["groups_revision"], imported_snapshot["groups_revision"])
        self.assertGreater(final["groups_revision"], race_snapshot["groups_revision"])
        self.assertEqual(self.current(), {self.key: 3})
        view = self.demand()["variables"]
        self.assertEqual({key: item["effective_period_ms"] for key, item in view.items()},
                         {self.key: 3})


class GroupMergeTests(GatewayCase):
    def test_shared_manual_watch_and_private_clients(self):
        def read():
            return self.snapshot()["device_schemes"][self.device_id]["manual_watch"]
        self.ok_change(action="watch_temporary", client_id="web", shared=True, key=self.key, period=20)
        self.assertEqual(read(), {self.key: 20})
        self.ok_change(action="watch_temporary", client_id="mcp:private", shared=True, key=self.key2, period=35)
        self.assertEqual(read(), {self.key: 20})
        self.ok_change(action="watch_temporary", client_id="vscode", shared=True, key=self.key, period=None)
        self.assertEqual(read(), {})
        self.assertEqual(self.current(), {self.key2: 35})

    def test_new_session_restores_independent_defaults(self):
        self.activate("启动测试")
        g = dict(self.group("g", "测试", {self.key: 20}, log_sites=["123:4"]),
                 log_enabled=False, default_enabled=False, default_log_enabled=True)
        self.ok_apply([g])
        self.assertEqual(self.current(), {self.key: 20})
        self.assert_error(self.apply([{**g, "default_log_enabled": "yes"}]), 422)
        self.ok_change(action="watch_temporary", client_id="web", shared=True, key=self.key2, period=40)
        self.assertEqual(self.snapshot()["device_schemes"][self.device_id]["manual_watch"], {self.key2: 40})
        unit = self.bench.devices[self.device_id]
        self.bench.add_device(unit.key, unit.name, MockTransport(unit.index), unit.index)
        self.assertEqual(self.snapshot()["device_schemes"][unit.key]["manual_watch"], {})
        group = self.snapshot()["device_schemes"][unit.key]["groups"][0]
        self.assertFalse(group["enabled"])
        self.assertTrue(group["log_enabled"])
        self.assertEqual(group["variables"], {self.key: 20})
        self.assertEqual(group["log_sites"], ["123:4"])

    def test_two_groups_same_variable_merge_to_fastest_period(self):
        self.activate("合并")
        snapshot = self.ok_apply([
            self.group("g-fast", "速度环", {self.key: 1}),
            self.group("g-slow", "转向", {self.key: 5}),
        ])
        self.assertEqual(self.current(), {self.key: 1})
        groups = self.scheme_groups(snapshot, "合并")
        self.assertEqual([(group["id"], group["order"], group["variables"]) for group in groups],
                         [("g-fast", 0, {self.key: 1}), ("g-slow", 1, {self.key: 5})])
        # Legacy flat watch is mirrored from enabled groups.
        self.assertEqual(snapshot["schemes"]["合并"]["watch"],
                         {self.device_id: {self.key: 1}})
        view = self.demand()
        item = view["variables"][self.key]
        self.assertEqual(item["requested_period_ms"], 1)
        self.assertEqual(item["effective_period_ms"], 1)
        self.assertEqual(item["name"], "a")
        consumers = {entry["consumer"]: entry for entry in item["consumers"]}
        self.assertEqual(consumers["group:g-fast"]["period_ms"], 1)
        self.assertEqual(consumers["group:g-slow"]["period_ms"], 5)
        self.assertEqual(consumers["group:g-fast"]["kind"], "group")
        self.assertEqual(consumers["group:g-slow"]["name"], "转向")

    def test_removing_groups_falls_back_1_5_20_then_releases(self):
        self.activate("回退")
        self.ok_apply([
            self.group("g-fast", "速度环", {self.key: 1}),
            self.group("g-slow", "转向", {self.key: 5}),
        ])
        self.assertEqual(self.current(), {self.key: 1})

        temporary = self.change(action="watch_temporary", key=self.key, period=20,
                                session_id=self.session(), base_revision=0)
        self.assertEqual(temporary.status_code, 200, temporary.text)
        self.assertEqual(self.current(), {self.key: 1})

        slow_only = self.ok_apply([self.group("g-slow", "转向", {self.key: 5})])
        self.assertEqual(self.current(), {self.key: 5}, "移除快组后应回退到 5 ms")
        self.assertEqual([group["id"] for group in self.scheme_groups(slow_only, "回退")],
                         ["g-slow"])
        consumers = {entry["consumer"] for entry in
                     self.demand()["variables"][self.key]["consumers"]}
        self.assertEqual(consumers, {"group:g-slow", "temporary"})

        self.ok_apply([])
        self.assertEqual(self.current(), {self.key: 20}, "只剩临时 20 ms 需求")
        self.assertEqual(self.scheme_groups(self.snapshot(), "回退"), [])

        removed = self.change(action="watch_temporary", key=self.key, period=None,
                              session_id=self.session(), base_revision=0)
        self.assertEqual(removed.status_code, 200, removed.text)
        self.assertEqual(self.current(), {})
        self.assertEqual(self.demand()["variables"], {})

    def test_disabled_group_contributes_nothing(self):
        self.activate("停用")
        self.ok_apply([self.group("g-off", "停用组", {self.key: 1}, enabled=False)])
        self.assertEqual(self.current(), {})
        self.assertEqual(self.demand()["variables"], {})
        self.assertEqual(self.scheme_groups(self.snapshot(), "停用")[0]["enabled"], False)
        self.assertEqual(self.scheme_groups(self.snapshot(), "停用")[0]["variables"],
                         {self.key: 1})

        self.ok_change(action="scheme_load", name="停用")
        snapshot = self.ok_apply([
            self.group("g-off", "停用组", {self.key: 1}, enabled=False),
            self.group("g-on", "启用组", {self.key: 4}),
        ])
        self.assertEqual(self.current(), {self.key: 4})
        self.assertEqual(self.demand()["variables"][self.key]["consumers"][0]["group_id"], "g-on")
        self.assertEqual(snapshot["schemes"]["停用"]["watch"], {self.device_id: {self.key: 4}})

    def test_groups_apply_replaces_per_build_and_keeps_other_builds(self):
        self.activate("分固件")
        self.ok_apply([self.group("g-a", "当前固件", {self.key: 2})])
        other_build = "c" * 32
        snapshot = self.ok_apply([
            self.group("g-b", "其它固件", {self.key2: 3}, build_id=other_build),
        ], build_id=other_build)
        self.assertEqual(self.current(), {self.key: 2})
        stored = self.scheme_groups(snapshot, "分固件")
        self.assertEqual({group["build_id"] for group in stored}, {self.build_id, other_build})
        self.assertEqual([group["id"] for group in
                          snapshot["device_schemes"][self.device_id]["groups"]], ["g-a"])

        self.ok_change(action="scheme_load", name="分固件")
        updated = self.ok_apply([self.group("g-a", "当前固件", {self.key: 6})])
        stored = self.scheme_groups(updated, "分固件")
        self.assertEqual({group["build_id"] for group in stored}, {self.build_id, other_build})
        self.assertEqual(self.current(), {self.key: 6})

    def test_group_order_and_rename_by_replacing_group_list(self):
        self.activate("排序")
        self.ok_apply([
            self.group("g1", "第一组", {self.key: 1}),
            self.group("g2", "第二组", {self.key2: 2}),
        ])
        self.ok_change(action="scheme_load", name="排序")
        snapshot = self.ok_apply([
            self.group("g2", "第二组改名", {self.key2: 9}),
            self.group("g1", "第一组", {self.key: 1}),
        ])
        groups = self.scheme_groups(snapshot, "排序")
        self.assertEqual([(group["id"], group["name"], group["order"]) for group in groups],
                         [("g2", "第二组改名", 0), ("g1", "第一组", 1)])
        self.assertEqual(self.current(), {self.key: 1, self.key2: 9})

    def test_groups_apply_requires_active_scheme(self):
        response = self.apply([self.group("g", "组", {self.key: 1})])
        self.assert_error(response, 422, "请先选择方案")

    def test_explicit_scheme_applies_without_activating(self):
        self.ok_change(action="scheme_create", name="A")
        self.ok_change(action="scheme_create", name="B")
        self.ok_change(action="scheme_load", name="A")
        response = self.change(action="groups_apply", scheme="B", base_groups_revision=0,
                               groups=[self.group("g-b", "B组", {self.key: 4})])
        snapshot = response.json()
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(snapshot["active_scheme"], "A")
        self.assertEqual([group["id"] for group in self.scheme_groups(snapshot, "B")], ["g-b"])
        self.assertEqual(self.scheme_groups(snapshot, "A"), [])
        self.assertEqual(self.current(), {})

    def test_group_log_sites_are_merged_into_log_plan(self):
        if getattr(self.app.state, "log_service", None) is None:
            self.skipTest("LOG service disabled")
        self.activate("日志组")
        site = DEMO_LOG_SITE
        snapshot = self.ok_apply([
            self.group("g-log", "日志组", {self.key: 10},
                       log_sites=[site, site], period=50, alarm=True),
        ])
        group = self.scheme_groups(snapshot, "日志组")[0]
        self.assertEqual(group["log_sites"], [site])
        self.assertEqual(group["log_period_ms"], 50)
        self.assertTrue(group["log_alarm"])

        logs = self.client.get("/api/v1/logs", params={
            "device_id": self.device_id, "client_id": "p0-tests"})
        self.assertEqual(logs.status_code, 200, logs.text)
        view = logs.json()
        summary = view["groups"][0]
        self.assertEqual(summary["id"], "g-log")
        self.assertEqual(summary["state"], "ready")
        self.assertEqual(summary["matched_sites"], [site])
        self.assertEqual(summary["period_ms"], 50)
        self.assertTrue(summary["alarm"])
        self.assertEqual(view["merged"]["count"], 1)
        self.assertEqual(view["merged"]["sites"]["1"]["sources"][0]["kind"], "group")
        active = wait_for(lambda: (self.client.get("/api/v1/logs", params={
            "device_id": self.device_id, "client_id": "p0-tests"}).json().get("active")))
        self.assertEqual(active, [1])


class GroupValidationTests(GatewayCase):
    def setUp(self):
        super().setUp()
        self.activate("校验")
        self.ok_apply([self.group("g-ok", "基线", {self.key: 3})])

    def _assert_unchanged(self, before, response):
        self.assert_error(response, 422)
        after = self.snapshot()
        self.assertEqual(after["revision"], before["revision"])
        self.assertEqual(after["groups_revision"], before["groups_revision"])
        self.assertEqual(after["schemes"]["校验"]["groups"], before["schemes"]["校验"]["groups"])
        self.assertEqual(self.current(), {self.key: 3})

    def test_invalid_groups_roll_back_atomically(self):
        many_groups = [self.group(f"g{i}", f"组{i}", {self.key: 1}) for i in range(33)]
        many_variables = {f"var-{index}": 1 for index in range(33)}
        many_sites = [f"1:{index}" for index in range(49)]
        cases = [
            (many_groups, "不超过 32 组"),
            ([self.group("dup", "一", {self.key: 1}), self.group("dup", "二", {self.key: 2})],
             "id 重复"),
            ([self.group("g0", "周期零", {self.key: 0})], "1–65535"),
            ([self.group("g0", "周期越界", {self.key: 65536})], "1–65535"),
            ([self.group("g0", "周期类型", {self.key: "5"})], "1–65535"),
            ([self.group("g0", "变量过多", many_variables)], "超过 32 项"),
            ([self.group("g0", "站点过多", {self.key: 1}, log_sites=many_sites)], "超过 48 项"),
            ([self.group("g0", "坏站点", {self.key: 1}, log_sites=["abc"])], "LOG 站点 key 格式无效"),
            ([self.group("g0", "", {self.key: 1})], "1–64"),
            ([self.group("g0", "名" * 65, {self.key: 1})], "1–64"),
            ([self.group("g0", "坏开关", {self.key: 1}, enabled="yes")], "布尔值"),
            ([self.group("g0", "坏固件", {self.key: 1}, build_id="f" * 32)], "build_id 与当前固件不一致"),
        ]
        for groups, message in cases:
            before = self.snapshot()
            response = self.apply(groups)
            self.assert_error(response, 422, message)
            after = self.snapshot()
            self.assertEqual(after["revision"], before["revision"], message)
            self.assertEqual(after["groups_revision"], before["groups_revision"], message)
            self.assertEqual(after["schemes"]["校验"]["groups"],
                             before["schemes"]["校验"]["groups"], message)
            self.assertEqual(self.current(), {self.key: 3}, message)

    def test_stale_base_groups_revision_returns_conflict_snapshot(self):
        before = self.snapshot()
        response = self.apply([self.group("g-new", "新组", {self.key: 1})],
                              base_groups_revision=before["groups_revision"] - 1)
        self.assert_error(response, 409, "订阅组版本已更新")
        payload = response.json()
        self.assertIn("snapshot", payload)
        self.assertEqual(payload["snapshot"]["schemes"]["校验"]["groups"],
                         before["schemes"]["校验"]["groups"])
        self.assertEqual(payload["snapshot"]["groups_revision"], before["groups_revision"])
        self.assertEqual(self.current(), {self.key: 3})

    def test_missing_base_groups_revision_is_accepted(self):
        response = self.change(action="groups_apply",
                               groups=[self.group("g-no-base", "无版本", {self.key: 2})])
        self.assertEqual(response.status_code, 200, response.text)

    def test_device_capacity_overflow_rolls_back(self):
        # MockTransport.max_groups is 4: five distinct periods exceed the MCU's
        # period-group capacity. The gateway must reject the whole request and
        # restore the previous groups and sampling demand.
        before = self.snapshot()
        groups = [self.group(f"g{i}", f"组{i}", {self.variables[i]: i + 1})
                  for i in range(5)]
        response = self.apply(groups)
        self.assert_error(response, 422, "容量")
        after = self.snapshot()
        self.assertEqual(after["revision"], before["revision"])
        self.assertEqual(after["groups_revision"], before["groups_revision"])
        self.assertEqual(after["schemes"]["校验"]["groups"],
                         before["schemes"]["校验"]["groups"])
        self.assertEqual(self.current(), {self.key: 3})

    def test_cross_build_group_total_limit_rolls_back(self):
        # The 32-group limit is per device across *all* builds: groups kept for
        # other builds plus the groups submitted for the current build must fit.
        other_build = "c" * 32
        extra = [self.group(f"g-more-{index:02d}", f"补充{index}", {self.key: 1 + (index % 4)})
                 for index in range(32)]
        filled = self.ok_apply(extra)
        self.assertEqual(len(self.scheme_groups(filled, "校验")), 32)

        before = self.snapshot()
        demand_before = self.demand()
        response = self.apply(
            [self.group("g-other-build", "其它固件", {self.key2: 3}, build_id=other_build)],
            build_id=other_build)
        self.assert_error(response, 422, "32")
        self.assertIn("超过 32 组", response.text)
        self.assertIn("保留 32 组", response.text)
        after = self.snapshot()
        self.assertEqual(after["revision"], before["revision"])
        self.assertEqual(after["groups_revision"], before["groups_revision"])
        self.assertEqual(after["schemes"]["校验"]["groups"],
                         before["schemes"]["校验"]["groups"])
        self.assertEqual(len(self.scheme_groups(after, "校验")), 32)
        self.assertEqual(self.current(), {self.key: 1})
        self.assertEqual(self.demand(), demand_before)

    def test_request_id_is_idempotent_and_cannot_be_reused(self):
        snapshot = self.snapshot()
        body = dict(request_id="same-request", client_id="p0-tests",
                    base_revision=snapshot["revision"], device_id=self.device_id,
                    session_id=self.session(), action="groups_apply",
                    base_groups_revision=snapshot["groups_revision"],
                    groups=[self.group("g-idem", "幂等", {self.key: 2})])
        first = self.client.post("/api/v1/workspace", json=body)
        self.assertEqual(first.status_code, 200, first.text)
        # An identical retry (same request_id and payload) returns the cached answer.
        second = self.client.post("/api/v1/workspace", json=body)
        self.assertEqual(second.status_code, 200, second.text)
        self.assertEqual(second.json()["revision"], first.json()["revision"])
        # Reusing the id for a different payload is a conflict, not a silent replay.
        reused = self.client.post("/api/v1/workspace", json=dict(
            body, groups=[self.group("g-other", "另一个", {self.key: 5})]))
        self.assert_error(reused, 409, "请求 ID 已被另一个操作使用")


class LegacyClientCompatTests(GatewayCase):
    def test_old_client_watch_edits_only_default_group(self):
        self.activate("旧客户端")
        self.ok_apply([
            self.group("g-fast", "速度环", {self.key: 1}),
            self.group("g-slow", "转向", {self.key: 5}),
        ])
        added = self.ok_change(action="watch", key=self.key2, period=7)
        groups = self.scheme_groups(added, "旧客户端")
        self.assertEqual([group["id"] for group in groups[:2]], ["g-fast", "g-slow"])
        default = next(group for group in groups if group["name"] == "默认组")
        self.assertEqual(default["variables"], {self.key2: 7})
        self.assertEqual(self.current(), {self.key: 1, self.key2: 7})

        # Removing a variable the old client never added to the default group
        # must not touch the new groups.
        removed = self.ok_change(action="watch", key=self.key, period=None)
        groups = self.scheme_groups(removed, "旧客户端")
        self.assertEqual([group["variables"] for group in groups[:2]],
                         [{self.key: 1}, {self.key: 5}])
        self.assertEqual(self.current(), {self.key: 1, self.key2: 7})

        # A second old-client edit adds a relation to the default group only;
        # the variable stays in both groups and merges to the fastest period.
        edited = self.ok_change(action="watch", key=self.key, period=9)
        groups = self.scheme_groups(edited, "旧客户端")
        default = next(group for group in groups if group["name"] == "默认组")
        self.assertEqual(default["variables"], {self.key2: 7, self.key: 9})
        self.assertEqual(self.current()[self.key], 1)
        consumer_ids = {entry["consumer"] for entry in
                        self.demand()["variables"][self.key]["consumers"]}
        self.assertIn("group:g-fast", consumer_ids)
        self.assertIn("group:g-slow", consumer_ids)
        self.assertTrue(any(consumer.startswith("group:grp_") for consumer in consumer_ids))

    def test_scheme_save_keeps_existing_groups_and_never_becomes_full_copy(self):
        self.activate("保存")
        self.ok_apply([self.group("g1", "G1", {self.key: 4})])
        saved = self.ok_change(action="scheme_save", name="保存")
        self.assertEqual([group["id"] for group in self.scheme_groups(saved, "保存")], ["g1"])
        self.assertEqual(list(saved["schemes"]), ["保存"])

        snapshot = self.ok_change(action="scheme_save", name="快照")
        self.assertIn("快照", snapshot["schemes"])
        # scheme_save is only the legacy watch/plots/favorites snapshot;
        # complete copies must use scheme_copy (groups are not duplicated).
        self.assertNotIn("g1", [group["id"] for group in self.scheme_groups(snapshot, "快照")])
        self.assertEqual([group["id"] for group in self.scheme_groups(snapshot, "保存")],
                         ["g1"])

    def test_flat_watch_mirror_tracks_enabled_groups(self):
        """Regression: groups_apply mirrors enabled groups into top-level watch.

        The legacy plugin reads top-level ``watch`` from GET /workspace; it must
        reflect the enabled-group mirror right after groups_apply, without
        requiring a scheme_load.
        """

        self.activate("镜像")
        snapshot = self.ok_apply([
            self.group("g-fast", "速度环", {self.key: 1}),
            self.group("g-slow", "转向", {self.key: 5}),
            self.group("g-off", "停用", {self.key2: 9}, enabled=False),
        ])
        self.assertEqual(snapshot["watch"], {self.device_id: {self.key: 1}})
        fresh = self.snapshot()
        self.assertEqual(fresh["watch"], {self.device_id: {self.key: 1}})
        self.assertEqual(fresh["device_schemes"][self.device_id]["watch"], {self.key: 1})

    def test_delete_scheme_does_not_touch_other_schemes_or_flash(self):
        self.activate("A")
        self.ok_apply([self.group("g-a", "A组", {self.key: 3})])
        self.ok_change(action="scheme_create", name="B")
        flash_before = self.client.get("/api/v1/flash?device_id=%s" % self.device_id).json()
        self.ok_change(action="scheme_load", name="B")
        self.ok_apply([self.group("g-b", "B组", {self.key: 8})])
        deleted = self.ok_change(action="scheme_delete", name="B")
        self.assertNotIn("B", deleted["schemes"])
        self.assertIsNone(deleted.get("active_scheme"))
        self.assertEqual([group["id"] for group in self.scheme_groups(deleted, "A")], ["g-a"])
        flash_after = self.client.get("/api/v1/flash?device_id=%s" % self.device_id).json()
        self.assertEqual(flash_after["records"], flash_before["records"])
        self.assertEqual(int(self.bench.devices[self.device_id].backend.counters.get("WRITE", 0)), 0)


class SchemeSwitchTests(GatewayCase):
    def test_switching_scheme_applies_the_new_scheme_groups(self):
        """Regression: scheme_load reconfigures devices with the loaded scheme.

        Scheme A samples at 3 ms and B at 8 ms; loading either scheme must leave
        the device on that scheme's period (no one-scheme lag).
        """

        self.activate("A")
        self.ok_apply([self.group("g-a", "A组", {self.key: 3})])
        self.assertEqual(self.current(), {self.key: 3})
        self.activate("B")
        self.ok_apply([self.group("g-b", "B组", {self.key: 8})])
        self.assertEqual(self.current(), {self.key: 8})
        snapshot = self.ok_change(action="scheme_load", name="A")
        self.assertEqual(snapshot["active_scheme"], "A")
        self.assertEqual(self.current(), {self.key: 3})

    def test_switching_scheme_does_not_write_flash_or_clear_other_scheme(self):
        self.activate("甲")
        self.ok_apply([self.group("g-甲", "甲组", {self.key: 3})])
        flash = self.client.get("/api/v1/flash?device_id=%s" % self.device_id).json()
        counters = dict(self.bench.devices[self.device_id].backend.counters)
        self.activate("乙")
        self.ok_apply([self.group("g-乙", "乙组", {self.key: 7})])
        self.ok_change(action="scheme_load", name="甲")
        after = self.snapshot()
        self.assertEqual([group["id"] for group in self.scheme_groups(after, "甲")], ["g-甲"])
        self.assertEqual([group["id"] for group in self.scheme_groups(after, "乙")], ["g-乙"])
        self.assertEqual(self.client.get(
            "/api/v1/flash?device_id=%s" % self.device_id).json()["records"], flash["records"])
        backend = self.bench.devices[self.device_id].backend
        self.assertEqual(int(backend.counters.get("WRITE", 0)), int(counters.get("WRITE", 0)))
        self.assertEqual(int(backend.counters.get("PERSIST", 0)), int(counters.get("PERSIST", 0)))

    def test_delete_active_scheme_reconfigures_device_to_retained_demand(self):
        """Regression: deleting the active scheme reconfigures online devices.

        Top-level ``watch/plots/favorites`` are intentionally retained (old
        clients keep their last mirror), so after the delete the merged demand
        falls back to that retained config.  The device must be reconfigured to
        match ``/demand``; other schemes and temporary subscriptions stay intact.
        """

        self.activate("活动")
        self.ok_apply([self.group("g-fast", "快组", {self.key: 1})])
        temporary = self.change(action="watch_temporary", key=self.key, period=20,
                                session_id=self.session(), base_revision=0)
        self.assertEqual(temporary.status_code, 200, temporary.text)
        # Simulate a device still sampling the old 20 ms group configuration
        # while the active scheme mirror (and retained top-level watch) is 1 ms.
        backend = self.bench.devices[self.device_id].backend
        variable = backend.current[self.key][0]
        backend.current[self.key] = (variable, 20)
        self.assertEqual(self.current(), {self.key: 20})
        self.assertEqual(self.demand()["variables"][self.key]["effective_period_ms"], 1)

        deleted = self.ok_change(action="scheme_delete", name="活动")
        self.assertNotIn("活动", deleted["schemes"])
        self.assertIsNone(deleted.get("active_scheme"))
        self.assertEqual(deleted["watch"], {self.device_id: {self.key: 1}})
        view = self.demand()
        self.assertEqual(view["variables"][self.key]["effective_period_ms"], 1)
        self.assertEqual({entry["consumer"] for entry in
                          view["variables"][self.key]["consumers"]}, {"watch", "temporary"})
        self.assertEqual(self.current(), {self.key: 1},
                         "删除活动方案后设备应重配到 /demand 的周期")

        # Removing the temporary watcher leaves only the retained flat watch;
        # no residual group demand from the deleted active scheme remains.
        released = self.change(action="watch_temporary", key=self.key, period=None,
                               session_id=self.session(), base_revision=0)
        self.assertEqual(released.status_code, 200, released.text)
        view = self.demand()
        self.assertEqual(view["variables"][self.key]["effective_period_ms"], 1)
        self.assertEqual({entry["consumer"] for entry in
                          view["variables"][self.key]["consumers"]}, {"watch"})
        self.assertEqual(self.current(), {self.key: 1})

    def test_delete_active_scheme_rolls_back_when_reconfigure_fails(self):
        self.activate("保留")
        self.ok_apply([self.group("g-keep", "保留组", {self.key: 3})])
        backend = self.bench.devices[self.device_id].backend
        original_configure = backend.configure
        state = {"fail": True}
        calls = []

        async def failing_configure(desired):
            calls.append(dict(desired))
            if state["fail"]:
                state["fail"] = False
                raise ValueError("模拟删除重配失败")
            return original_configure(desired)

        backend.configure = failing_configure
        try:
            before = self.snapshot()
            response = self.change(action="scheme_delete", name="保留")
            self.assert_error(response, 422, "模拟删除重配失败")
            after = self.snapshot()
            self.assertIn("保留", after["schemes"])
            self.assertEqual(after["active_scheme"], "保留")
            self.assertEqual(after["revision"], before["revision"])
            self.assertEqual(after["groups_revision"], before["groups_revision"])
            self.assertEqual([group["id"] for group in self.scheme_groups(after, "保留")],
                             ["g-keep"])
            self.assertEqual(self.current(), {self.key: 3})
            # The failed delete was rolled back; retrying after the transient
            # fault succeeds and still matches the retained top-level watch.
            deleted = self.ok_change(action="scheme_delete", name="保留")
            self.assertIsNone(deleted.get("active_scheme"))
            self.assertEqual(self.demand()["variables"][self.key]["effective_period_ms"], 3)
            self.assertEqual(self.current(), {self.key: 3})
            self.assertGreaterEqual(len(calls), 2)
        finally:
            backend.configure = original_configure

    def test_export_then_import_keeps_cross_build_groups_within_limit(self):
        self.activate("跨固件导出")
        self.ok_apply([
            self.group("gb-a1", "A组1", {self.key: 2}),
            self.group("gb-a2", "A组2", {self.key2: 6}),
        ])
        other_build = "c" * 32
        self.ok_apply([
            self.group("gb-b1", "B组1", {self.key: 3}, build_id=other_build),
            self.group("gb-b2", "B组2", {self.key2: 7}, build_id=other_build),
        ], build_id=other_build)
        snapshot = self.snapshot()
        stored = self.scheme_groups(snapshot, "跨固件导出")
        self.assertEqual(len(stored), 4)
        self.assertEqual({group["build_id"] for group in stored},
                         {self.build_id, other_build})

        exported = self.client.get("/api/v1/schemes/export",
                                   params={"scheme_id": "跨固件导出"})
        self.assertEqual(exported.status_code, 200, exported.text)
        document = exported.json()
        self.assertEqual(len(document["scheme"]["groups"][self.device_id]), 4)
        # Import preserving the device mapping: both builds' groups survive
        # and still fit the per-device total.
        imported = self.client.post("/api/v1/schemes/import", json={
            "document": document, "name": "跨固件导入"})
        self.assertEqual(imported.status_code, 200, imported.text)
        groups = imported.json()["snapshot"]["schemes"]["跨固件导入"]["groups"][self.device_id]
        self.assertEqual(len(groups), 4)
        self.assertEqual({group["build_id"] for group in groups},
                         {self.build_id, other_build})
        self.assertEqual(sorted(group["name"] for group in groups),
                         ["A组1", "A组2", "B组1", "B组2"])

        # Import remapping to the current device flattens every group to the
        # current build; the total (4) is still within 32.
        remapped = self.client.post("/api/v1/schemes/import", json={
            "document": document, "name": "跨固件导入目标",
            "target_device_id": self.device_id})
        self.assertEqual(remapped.status_code, 200, remapped.text)
        target = remapped.json()["snapshot"]["schemes"]["跨固件导入目标"]["groups"][self.device_id]
        self.assertEqual(len(target), 4)
        self.assertEqual({group["build_id"] for group in target}, {self.build_id})


class GroupContractTests(GatewayCase):
    def test_explicit_versioned_migration_only_into_empty_scheme(self):
        initial = self.activate("共享方案")
        group = self.group("local-1", "插件本地组", {self.key: 2})
        applied = self.ok_change(action="groups_migrate", groups=[group],
                                 base_groups_revision=initial["groups_revision"])
        self.assertEqual(self.current(), {self.key: 2})
        self.assertEqual(applied["groups_revision"], initial["groups_revision"] + 1)
        for revision in (initial["groups_revision"], applied["groups_revision"]):
            rejected = self.change(action="groups_migrate", groups=[], base_groups_revision=revision)
            self.assertEqual(rejected.status_code, 409, rejected.text)
            self.assertEqual(self.snapshot()["schemes"], applied["schemes"])

    def test_unversioned_migration_cannot_replace_groups(self):
        self.activate("当前方案")
        before = self.client.get("/api/v1/workspace").json()
        response = self.change(action="groups_migrate", groups=[
            self.group("local-1", "插件本地组", {self.key: 2}),
        ])
        self.assertEqual(response.status_code, 422, response.text)
        after = self.client.get("/api/v1/workspace").json()
        for field in ("revision", "groups_revision", "schemes"):
            self.assertEqual(before[field], after[field])


class StartupLegacyMigrationTests(unittest.TestCase):
    """Startup must never synthesize subscriptions."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.data = Path(self.temp.name) / "host"
        self.index = demo_index("demo-a")
        self.key = self.index["variables"][0]["key"]
        self.build_id = self.index["build_id"]

    def start(self, schemes, active):
        store = Store(self.data)
        store.put("workspace", dict(revision=0, selected=None, watch={}, plots={},
                                    favorites={}, schemes=schemes,
                                    active_scheme=active))
        store.db.close()
        app = create_app(Settings(mode="host", data_dir=self.data, demo=True))
        client = TestClient(app, raise_server_exceptions=False)
        client.__enter__()
        self.addCleanup(client.__exit__, None, None, None)
        self.app, self.client = app, client
        response = client.get("/api/v1/workspace")
        self.assertEqual(response.status_code, 200, response.text)
        snapshot = response.json()
        return snapshot

    def test_flat_watch_does_not_create_groups(self):
        legacy = {"watch": {"demo-a": {self.key: 5}}}
        snapshot = self.start({"Legacy": legacy}, "Legacy")
        self.assertEqual(snapshot["schemes"]["Legacy"]["groups"], {})
        self.assertEqual(snapshot["groups_revision"], 0)


if __name__ == "__main__":
    unittest.main()
