"""P0 regressions for multi-group LOG subscription merging in LogService."""

from __future__ import annotations

import asyncio
from collections import Counter
from copy import deepcopy
from pathlib import Path
import sys
import tempfile
import time
import unittest
import warnings

import httpx
warnings.filterwarnings("ignore", message=r"Using `httpx` with `starlette\.testclient` is deprecated.*")
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "gateway") not in sys.path:
    sys.path.insert(0, str(ROOT / "gateway"))

from smartcar_debug import schemes as scheme_util  # noqa: E402
from smartcar_debug.agent_protocol import FEATURE_LOG, FEATURE_PARAM_FLASH, LOG_CAPACITY  # noqa: E402
from smartcar_debug.app import create_app  # noqa: E402
from smartcar_debug.log_index import file_key  # noqa: E402
from smartcar_debug.log_service import LogService, catalog as validate_catalog, temporary_key  # noqa: E402
from smartcar_debug.mock import demo_index  # noqa: E402
from smartcar_debug.remote import RemoteTransport  # noqa: E402
from smartcar_debug.settings import Settings  # noqa: E402
from smartcar_debug.store import Store  # noqa: E402
from smartcar_debug.workbench import Workbench  # noqa: E402


DEFAULT_LINES = [
    ("main.c", 10, "speed=%u"),      # id 1
    ("main.c", 20, "mode=%u"),       # id 2
    ("control.c", 30, "pid=%d"),     # id 3
    ("control.c", 40, "target=%d"),  # id 4
    ("sensor.c", 50, "gyro=%d"),     # id 5
]


def site_key_for(source, line):
    return f"{file_key(source)}:{line}"


def make_catalog(build_id, artifact, lines):
    return {
        "format": "smartcar-log-index",
        "version": 1,
        "binding": "dwarf5",
        "build_id": build_id,
        "artifact_sha256": artifact,
        "sites": [
            {"eligible": True, "source": source, "line": line,
             "file_key": file_key(source), "format": template}
            for source, line, template in lines
        ],
    }


def group(group_id, name, sites, *, period=100, alarm=False, enabled=True, build_id="", order=0):
    return scheme_util.validate_group({
        "id": group_id,
        "name": name,
        "order": order,
        "enabled": enabled,
        "build_id": build_id,
        "variables": {},
        "log_sites": list(sites),
        "log_period_ms": period,
        "log_alarm": alarm,
    }, order)


async def wait_until(predicate, timeout=4.0):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        if predicate():
            return True
        await asyncio.sleep(0.02)
    return predicate()


class StubTransport:
    slots = 32
    min_period = 1
    max_groups = 4
    arch = "EM_ARM"
    endian = "little"
    bits = 32
    protocol = 2
    image_supported = False
    features = FEATURE_LOG | FEATURE_PARAM_FLASH
    features_known = True

    def __init__(self, build_id, *, session="session-1", boot_id="boot-1", online=True):
        self.build_id = build_id
        self.boot_id = boot_id
        self.session = session
        self.online = online
        self.counters = Counter()
        self.generation = 1
        self.current = {}
        self.writes = {}
        self.log_calls = []
        self.log_rules = []
        self.log_generation = 0
        self.log_stats = {}
        self.firmware_stats = {}

    async def configure(self, desired):
        if not self.online:
            raise ValueError("设备离线")
        self.current = dict(desired)

    async def configure_logs(self, *, build_id, generation, sites):
        if not self.online:
            raise ValueError("设备离线")
        if build_id != self.build_id:
            raise ValueError("日志目录与运行固件不匹配")
        sites = [tuple(site) for site in sites]
        if len(sites) > LOG_CAPACITY:
            raise ValueError("日志调用点数量超过固件容量")
        self.log_calls.append(sites)
        self.log_rules = sites
        self.log_generation = generation
        self.counters["LOG_SET"] += 1

    def logs(self):
        return []

    def samples(self):
        return []

    async def close(self):
        self.online = False


class LogGroupTestCase(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.temp_path = Path(temp.name)
        self.store = Store(self.temp_path)
        self.addCleanup(self.store.db.close)
        self.settings = Settings(mode="host", data_dir=self.temp_path)
        self.bench = Workbench(self.settings, self.store, "test-instance")
        self.service = LogService(self.bench)
        self.bench.log_service = self.service
        self.index = self.store.insert(demo_index("dev-a"), "test")
        self.build = self.index["build_id"]
        self.artifact = self.index["artifact"]
        self.stub = StubTransport(self.build)
        self.bench.add_device("dev", "dev", self.stub, self.index)
        self.unit = self.bench.devices["dev"]
        self.other_index = self.store.insert(demo_index("dev-b"), "test")
        self.other_build = self.other_index["build_id"]
        self.other_artifact = self.other_index["artifact"]
        self.lines = list(DEFAULT_LINES)
        self.keys = {index + 1: site_key_for(source, line)
                     for index, (source, line, _) in enumerate(self.lines)}

    def install_catalog(self, *, build=None, artifact=None, lines=None):
        build = build or self.build
        artifact = artifact or (self.other_artifact if build == self.other_build else self.artifact)
        lines = self.lines if lines is None else lines
        document = make_catalog(build, artifact, lines)
        value = validate_catalog(document, build, artifact)
        self.store.put("logs/index/" + build, value)
        return document, value

    def install_groups(self, *groups, active=True, scheme="方案"):
        body = scheme_util.new_scheme(scheme)
        body["groups"] = {"dev": list(groups)} if groups else {}
        body = scheme_util.normalize_scheme(body, scheme, self.build)
        config = deepcopy(self.bench.config)
        config["schemes"] = {scheme: body}
        config["active_scheme"] = scheme if active else None
        self.bench.config = config
        return body

    def set_groups(self, *groups):
        config = deepcopy(self.bench.config)
        config["schemes"]["方案"]["groups"]["dev"] = list(groups)
        self.bench.config = config

    def view(self, actor=("local", "viewer")):
        return self.service.view(self.unit, actor)

class GroupMergeTests(LogGroupTestCase):
    def test_log_switch_independent_of_variable_switch(self):
        self.install_catalog()
        for variables_on in (True, False):
            for logs_on in (True, False):
                self.install_groups(dict(group("g", "速度", [self.keys[1]], enabled=variables_on),
                                         log_enabled=logs_on))
                self.assertEqual(self.view()["group_sites"], [1] if logs_on else [])

    def test_group_merge_auto_applies_and_removal_falls_back(self):
        async def scenario():
            self.install_catalog()
            self.install_groups(
                group("g1", "速度环", [self.keys[1], self.keys[3]], period=20, order=0),
                group("g2", "转向", [self.keys[1], self.keys[5]], period=5, alarm=True, order=1),
                group("g3", "停用组", [self.keys[4]], period=1, enabled=False, order=2),
                group("g4", "旧固件组", [self.keys[2]], period=1, order=3, build_id=self.other_build),
            )
            task = asyncio.create_task(self.service.run())
            try:
                first = [
                    (file_key("main.c"), 10, 1, 5, True),
                    (file_key("control.c"), 30, 3, 20, False),
                    (file_key("sensor.c"), 50, 5, 5, True),
                ]
                self.assertTrue(await wait_until(lambda: len(self.stub.log_calls) >= 1),
                                "run() did not apply the merged group rules")
                self.assertEqual(self.stub.log_calls[0], first)

                view = self.view()
                self.assertEqual([site["key"] for site in view["sites"]], list(self.keys.values()))
                self.assertEqual(view["active"], [1, 3, 5])
                self.assertNotIn("persistent", view)
                self.assertEqual(view["temporary"], [])
                self.assertEqual(view["group_sites"], [1, 3, 5])
                self.assertEqual(view["group_keys"], [self.keys[1], self.keys[3], self.keys[5]])
                self.assertEqual(view["group_state"], "ready")
                self.assertEqual(view["group_missing_sites"], [])
                self.assertEqual(view["rules"], [list(rule) for rule in first])
                self.assertEqual(view["merged"]["count"], 3)
                self.assertFalse(view["merged"]["over_limit"])
                self.assertEqual(view["merged"]["limit"], LOG_CAPACITY)
                self.assertIsNone(view["error"])

                summaries = {item["id"]: item for item in view["groups"]}
                self.assertEqual(set(summaries), {"g1", "g2", "g3"})
                self.assertEqual(summaries["g1"]["state"], "ready")
                self.assertEqual(summaries["g1"]["site_ids"], [1, 3])
                self.assertEqual(summaries["g2"]["site_ids"], [1, 5])
                self.assertEqual(summaries["g2"]["period_ms"], 5)
                self.assertTrue(summaries["g2"]["alarm"])
                self.assertEqual(summaries["g3"]["state"], "disabled")
                self.assertEqual(summaries["g3"]["site_ids"], [4])
                self.assertNotIn("g4", summaries)

                merged = view["merged"]["sites"]
                self.assertEqual(set(merged), {"1", "3", "5"})
                self.assertEqual(merged["1"]["key"], self.keys[1])
                self.assertEqual(merged["1"]["period_ms"], 5)
                self.assertTrue(merged["1"]["alarm"])
                self.assertEqual({source["group_id"] for source in merged["1"]["sources"]},
                                 {"g1", "g2"})
                self.assertEqual(merged["3"]["period_ms"], 20)
                self.assertEqual(merged["5"]["period_ms"], 5)

                # Workbench demand_view consumes view["active"] + view["rules"].
                demand = self.bench.demand_view(self.unit)["log_sites"]
                self.assertEqual(set(demand), {self.keys[1], self.keys[3], self.keys[5]})
                self.assertEqual(demand[self.keys[1]]["period_ms"], 5)
                self.assertTrue(demand[self.keys[1]]["alarm"])
                self.assertEqual(demand[self.keys[3]]["period_ms"], 20)

                # Removing one group re-applies only the remaining group demand.
                self.set_groups(*[g for g in self.bench.config["schemes"]["方案"]["groups"]["dev"]
                                  if g["id"] != "g2"])
                second = [
                    (file_key("main.c"), 10, 1, 20, False),
                    (file_key("control.c"), 30, 3, 20, False),
                ]
                self.assertTrue(await wait_until(lambda: len(self.stub.log_calls) >= 2))
                self.assertEqual(self.stub.log_calls[-1], second)
                view = self.view()
                self.assertEqual(view["active"], [1, 3])
                self.assertEqual(view["group_sites"], [1, 3])
                self.assertEqual(view["group_keys"], [self.keys[1], self.keys[3]])
                self.assertEqual(view["group_state"], "ready")
                self.assertEqual(set(view["merged"]["sites"]), {"1", "3"})
                self.assertNotIn("5", view["merged"]["sites"])

                # Removing the last contributing group releases all sites.
                self.set_groups(*[g for g in self.bench.config["schemes"]["方案"]["groups"]["dev"]
                                  if g["id"] != "g1"])
                self.assertTrue(await wait_until(lambda: len(self.stub.log_calls) >= 3))
                self.assertEqual(self.stub.log_calls[-1], [])
                view = self.view()
                self.assertEqual(view["active"], [])
                self.assertEqual(view["rules"], [])
                self.assertEqual(view["group_sites"], [])
                self.assertEqual(view["group_keys"], [])
                self.assertEqual(view["group_state"], "disabled")
                self.assertEqual(view["group_missing_sites"], [])
                self.assertEqual(view["merged"], {"count": 0, "limit": LOG_CAPACITY,
                                                  "over_limit": False, "sites": {}})
                self.assertIsNone(view["error"])
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

        asyncio.run(scenario())


class TemporaryAndLegacyTests(LogGroupTestCase):
    def test_temporary_priority_and_rejected_flat_rules(self):
        async def scenario():
            self.install_catalog()
            self.install_groups(
                group("g1", "速度环", [self.keys[1], self.keys[2]], period=50, order=0),
                group("g2", "转向", [self.keys[1]], period=20, alarm=True, order=1),
            )
            await self.service._apply(self.unit)
            self.assertEqual(self.stub.log_calls[-1], [
                (file_key("main.c"), 10, 1, 20, True),
                (file_key("main.c"), 20, 2, 50, False),
            ])

            session = self.stub.session
            c1 = ("local", "client-1")
            c2 = ("local", "client-2")
            select = lambda sites, period, alarm: {
                "action": "select", "sites": sites, "period_ms": period, "alarm": alarm,
                "session_id": session,
            }

            # A shorter temporary request wins the period; alarm is OR-ed.
            await self.service.change(self.unit, c1, select([1], 10, False))
            self.assertEqual(self.stub.log_calls[-1], [
                (file_key("main.c"), 10, 1, 10, True),
                (file_key("main.c"), 20, 2, 50, False),
            ])
            view = self.view(c1)
            self.assertEqual(view["temporary"], [1])
            self.assertEqual(view["temporary_rules"]["sites"], [1])
            self.assertNotIn("persistent", view)
            self.assertEqual(view["group_sites"], [1, 2])
            sources = view["merged"]["sites"]["1"]["sources"]
            self.assertEqual({source["kind"] for source in sources}, {"group", "temporary"})
            temporary_sources = [source for source in sources if source["kind"] == "temporary"]
            self.assertEqual([(s["period_ms"], s["alarm"]) for s in temporary_sources], [(10, False)])

            # Web and VS Code share one temporary request for the device session.
            await self.service.change(self.unit, c2, select([1], 30, False))
            self.assertEqual(self.stub.log_calls[-1], [
                (file_key("main.c"), 10, 1, 20, True),
                (file_key("main.c"), 20, 2, 50, False),
            ])
            view = self.view(c2)
            self.assertEqual(view["temporary"], [1])
            self.assertEqual(self.view(c1)["temporary_rules"]["period_ms"], 30)
            temporary_sources = [source for source in view["merged"]["sites"]["1"]["sources"]
                                 if source["kind"] == "temporary"]
            self.assertEqual({(s["period_ms"], s["alarm"]) for s in temporary_sources},
                             {(30, False)})

            # Clearing from either UI removes the shared temporary request.
            await self.service.change(self.unit, c1, select([], 100, False))
            self.assertEqual(self.stub.log_calls[-1], [
                (file_key("main.c"), 10, 1, 20, True),
                (file_key("main.c"), 20, 2, 50, False),
            ])
            view_c1 = self.view(c1)
            self.assertEqual(view_c1["temporary"], [])
            self.assertIsNone(view_c1["temporary_rules"])
            self.assertEqual(self.view(c2)["temporary"], [])

            # Re-adding temporarily and removing the alarm group leaves the
            # shared 30 ms temporary as the fastest demand.
            await self.service.change(self.unit, c2, select([1], 30, False))
            self.set_groups(group("g1", "速度环", [self.keys[1], self.keys[2]], period=50))
            await self.service._apply(self.unit)
            self.assertEqual(self.stub.log_calls[-1], [
                (file_key("main.c"), 10, 1, 30, False),
                (file_key("main.c"), 20, 2, 50, False),
            ])
            await self.service.change(self.unit, c2, select([], 100, False))
            self.assertEqual(self.stub.log_calls[-1], [
                (file_key("main.c"), 10, 1, 50, False),
                (file_key("main.c"), 20, 2, 50, False),
            ])

            legacy = {
                "action": "select", "sites": [3], "period_ms": 60, "alarm": True,
                "persistent": True, "scheme": "方案", "session_id": session,
            }
            before = self.view()
            with self.assertRaisesRegex(ValueError, "共享分组"):
                await self.service.change(self.unit, ("local", "web"), legacy)
            self.assertEqual(self.view()["merged"], before["merged"])

        asyncio.run(scenario())

    def test_archived_preferences_are_ignored(self):
        async def scenario():
            self.install_catalog()
            self.install_groups(group("g1", "速度环", [self.keys[1]], period=10), active=False)
            self.store.put(f"logs/preferences/{self.unit.key}/{self.unit.backend.build_id}",
                           {"sites": [2], "period_ms": 70, "alarm": True})
            await self.service._apply(self.unit)
            view = self.view()
            self.assertEqual(view["group_sites"], [])
            self.assertEqual(view["merged"]["count"], 0)
            self.assertFalse(any(self.stub.log_calls))

        asyncio.run(scenario())

    def test_temporary_renew_extended_and_expiry_releases_only_its_demand(self):
        async def scenario():
            self.install_catalog()
            self.install_groups(group("g1", "速度环", [self.keys[1]], period=20))
            await self.service._apply(self.unit)
            self.assertEqual(self.stub.log_calls[-1], [(file_key("main.c"), 10, 1, 20, False)])

            actor = ("local", "ttl-client")
            body = {"action": "select", "sites": [2], "period_ms": 5, "alarm": False,
                    "session_id": self.stub.session}
            await self.service.change(self.unit, actor, body)
            self.assertEqual(self.stub.log_calls[-1], [
                (file_key("main.c"), 10, 1, 20, False),
                (file_key("main.c"), 20, 2, 5, False),
            ])
            key = temporary_key(self.unit, actor)
            deadline = self.service.temporary[key][0]
            other = ("local", "other-ui")
            self.assertEqual(self.view(other)["temporary"], [2])
            await asyncio.sleep(0.01)
            await self.service.change(self.unit, other, {"action": "renew",
                                                        "session_id": self.stub.session})
            self.assertGreater(self.service.temporary[key][0], deadline)
            self.assertEqual(len(self.stub.log_calls), 2)  # renew alone does not reconfigure

            # Force the deadline past, then let run() expire and reconcile.
            _, request = self.service.temporary[key]
            self.service.temporary[key] = (time.monotonic() - 1, request)
            task = asyncio.create_task(self.service.run())
            try:
                self.assertTrue(await wait_until(lambda: len(self.stub.log_calls) >= 3))
                self.assertEqual(self.stub.log_calls[-1],
                                 [(file_key("main.c"), 10, 1, 20, False)])
                view = self.view(actor)
                self.assertEqual(view["temporary"], [])
                self.assertEqual(self.view(other)["temporary"], [])
                self.assertNotIn("2", view["merged"]["sites"])
                self.assertEqual(view["active"], [1])
                self.assertEqual(view["group_sites"], [1])
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

        asyncio.run(scenario())


class MissingCatalogTests(LogGroupTestCase):
    def test_missing_directory_then_import_and_missing_sites(self):
        async def scenario():
            missing_1 = "111111:999"
            missing_2 = "222222:888"
            self.install_groups(
                group("g1", "混合组", [self.keys[1], missing_1], period=20, order=0),
                group("g2", "可用组", [self.keys[1]], period=5, order=1),
                group("g3", "全缺失组", [missing_2], period=10, order=2),
            )

            # No catalog: nothing is mapped or sent, every group reports why.
            await self.service._apply(self.unit)
            self.assertEqual(self.stub.log_calls, [])
            view = self.view()
            self.assertEqual(view["sites"], [])
            self.assertEqual(view["active"], [])
            self.assertEqual(view["rules"], [])
            self.assertEqual(view["group_sites"], [])
            self.assertEqual(view["group_keys"], [])
            self.assertEqual(view["group_state"], "missing_directory")
            self.assertEqual(view["group_missing_sites"],
                             sorted([self.keys[1], missing_1, missing_2]))
            self.assertEqual(view["merged"]["count"], 0)
            self.assertIsNone(view["error"])
            summaries = {item["id"]: item for item in view["groups"]}
            for group_id in ("g1", "g2", "g3"):
                self.assertEqual(summaries[group_id]["state"], "missing_directory")
                self.assertEqual(summaries[group_id]["site_ids"], [])
            self.assertEqual(summaries["g1"]["missing_sites"], [self.keys[1], missing_1])
            self.assertEqual(summaries["g3"]["missing_sites"], [missing_2])

            # Import the verified catalog: matched sites are subscribable, the
            # missing key is reported without blocking the matched ones.
            document = make_catalog(self.build, self.artifact, self.lines)
            imported = await self.service.change(self.unit, ("local", "importer"), {
                "action": "import", "index": document, "session_id": self.stub.session,
            })
            self.assertEqual([site["key"] for site in imported["sites"]], list(self.keys.values()))
            summaries = {item["id"]: item for item in imported["groups"]}
            self.assertEqual(summaries["g1"]["state"], "partial")
            self.assertEqual(summaries["g1"]["matched_sites"], [self.keys[1]])
            self.assertEqual(summaries["g1"]["missing_sites"], [missing_1])
            self.assertEqual(summaries["g1"]["site_ids"], [1])
            self.assertEqual(summaries["g2"]["state"], "ready")
            self.assertEqual(summaries["g3"]["state"], "missing_sites")
            self.assertEqual(summaries["g3"]["missing_sites"], [missing_2])
            self.assertEqual(imported["group_sites"], [1])
            self.assertEqual(imported["group_keys"], [self.keys[1]])
            self.assertEqual(imported["group_state"], "partial")
            self.assertEqual(imported["group_missing_sites"], sorted([missing_1, missing_2]))
            self.assertEqual(imported["merged"]["count"], 1)
            self.assertEqual(imported["merged"]["sites"]["1"]["period_ms"], 5)
            self.assertEqual(imported["active"], [])
            self.assertEqual(self.stub.log_calls, [])

            await self.service._apply(self.unit)
            self.assertEqual(self.stub.log_calls[-1], [(file_key("main.c"), 10, 1, 5, False)])
            view = self.view()
            self.assertEqual(view["active"], [1])
            self.assertEqual(view["rules"], [[file_key("main.c"), 10, 1, 5, False]])
            self.assertIsNone(view["error"])

            # Removing the stale key makes the group ready; the merged rule does
            # not change, so no redundant LOG_SET is sent.
            self.set_groups(
                group("g1", "混合组", [self.keys[1]], period=20, order=0),
                group("g2", "可用组", [self.keys[1]], period=5, order=1),
                group("g3", "全缺失组", [missing_2], period=10, order=2),
            )
            before = len(self.stub.log_calls)
            await self.service._apply(self.unit)
            self.assertEqual(len(self.stub.log_calls), before)
            summaries = {item["id"]: item for item in self.view()["groups"]}
            self.assertEqual(summaries["g1"]["state"], "ready")
            self.assertEqual(summaries["g3"]["state"], "missing_sites")
            self.assertEqual(self.view()["group_state"], "partial")
            self.assertEqual(self.view()["group_missing_sites"], [missing_2])

            # Losing the catalog must release applied rules rather than leave
            # stale rules on the MCU.
            self.store.put("logs/index/" + self.build, {})
            await self.service._apply(self.unit)
            self.assertEqual(self.stub.log_calls[-1], [])
            view = self.view()
            self.assertEqual(view["sites"], [])
            self.assertEqual(view["active"], [])
            self.assertEqual(view["rules"], [])
            self.assertEqual(view["group_sites"], [])
            self.assertEqual(view["group_state"], "missing_directory")
            self.assertEqual(view["group_missing_sites"], sorted([self.keys[1], missing_2]))
            self.assertEqual(view["merged"]["count"], 0)
            self.assertEqual({item["state"] for item in view["groups"]}, {"missing_directory"})

        asyncio.run(scenario())


class LimitTests(LogGroupTestCase):
    def test_merged_limit_48_and_temporary_rollback(self):
        async def scenario():
            self.lines = [("many.c", number, f"v={number}") for number in range(1, 51)]
            self.keys = {number: site_key_for("many.c", number) for number in range(1, 51)}
            self.install_catalog()
            self.install_groups(
                group("g1", "前三十", [self.keys[number] for number in range(1, 31)], period=100),
                group("g2", "后二十", [self.keys[number] for number in range(31, 51)], period=50),
            )

            with self.assertRaises(ValueError) as caught:
                await self.service._apply(self.unit)
            self.assertIn("48", str(caught.exception))
            self.assertEqual(self.stub.log_calls, [])
            view = self.view()
            self.assertTrue(view["merged"]["over_limit"])
            self.assertEqual(view["merged"]["count"], 50)
            self.assertIn("48", view["error"])
            self.assertEqual(view["active"], [])
            self.assertEqual(len(view["group_sites"]), 50)
            self.assertEqual({item["state"] for item in view["groups"]}, {"ready"})

            # Shrinking the second group to 18 sites lands exactly on the cap.
            self.set_groups(
                group("g1", "前三十", [self.keys[number] for number in range(1, 31)], period=100),
                group("g2", "后十八", [self.keys[number] for number in range(31, 49)], period=50),
            )
            await self.service._apply(self.unit)
            self.assertEqual(len(self.stub.log_calls[-1]), 48)
            self.assertEqual([rule[2] for rule in self.stub.log_calls[-1]], list(range(1, 49)))
            self.assertEqual(self.stub.log_calls[-1][0][3], 100)
            self.assertEqual(self.stub.log_calls[-1][30][3], 50)
            view = self.view()
            self.assertEqual(view["merged"]["count"], 48)
            self.assertFalse(view["merged"]["over_limit"])
            self.assertIsNone(view["error"])
            self.assertEqual(len(view["active"]), 48)

            # A new temporary site would make 49: reject before storing it, and
            # never send an over-capacity LOG_SET.
            calls = len(self.stub.log_calls)
            with self.assertRaises(ValueError) as caught:
                await self.service.change(self.unit, ("local", "limit-client"), {
                    "action": "select", "sites": [49], "period_ms": 10, "alarm": False,
                    "session_id": self.stub.session,
                })
            self.assertIn("48", str(caught.exception))
            self.assertEqual(len(self.stub.log_calls), calls)
            view = self.view(("local", "limit-client"))
            self.assertEqual(view["temporary"], [])
            self.assertFalse(view["merged"]["over_limit"])
            self.assertEqual(view["merged"]["count"], 48)

            # A temporary request for an already-merged site does not increase
            # the unique-site count and is accepted (shorter period wins).
            await self.service.change(self.unit, ("local", "limit-client"), {
                "action": "select", "sites": [1], "period_ms": 5, "alarm": False,
                "session_id": self.stub.session,
            })
            self.assertEqual(len(self.stub.log_calls[-1]), 48)
            self.assertEqual(self.stub.log_calls[-1][0][3], 5)
            view = self.view(("local", "limit-client"))
            self.assertEqual(view["temporary"], [1])
            self.assertEqual(view["merged"]["count"], 48)

            await self.service.change(self.unit, ("local", "limit-client"), {
                "action": "select", "sites": [], "period_ms": 100, "alarm": False,
                "session_id": self.stub.session,
            })
            self.assertEqual(len(self.stub.log_calls[-1]), 48)
            self.assertEqual(self.stub.log_calls[-1][0][3], 100)
            self.assertEqual(self.view(("local", "limit-client"))["temporary"], [])

        asyncio.run(scenario())


class BuildAndSessionTests(LogGroupTestCase):
    def test_build_change_excludes_old_build_groups_and_catalog(self):
        async def scenario():
            self.install_catalog()
            self.install_groups(
                group("ga1", "A 速度", [self.keys[1]], period=20, order=0, build_id=self.build),
                group("ga2", "A 转向", [self.keys[3]], period=30, order=1, build_id=self.build),
            )
            await self.service._apply(self.unit)
            self.assertEqual(self.stub.log_calls[-1], [
                (file_key("main.c"), 10, 1, 20, False),
                (file_key("control.c"), 30, 3, 30, False),
            ])

            # New MCU build/session: build A groups and catalog must not be
            # applied to build B.
            self.stub.build_id = self.other_build
            self.stub.session = "session-b"
            self.stub.boot_id = "boot-b"
            self.stub.log_rules = []
            await self.service._apply(self.unit)
            self.assertEqual(len(self.stub.log_calls), 1)  # no stale LOG_SET
            view = self.view()
            self.assertEqual(view["build_id"], self.other_build)
            self.assertEqual(view["sites"], [])
            self.assertEqual(view["active"], [])
            self.assertEqual(view["rules"], [])
            self.assertEqual(view["groups"], [])
            self.assertEqual(view["group_sites"], [])
            self.assertEqual(view["group_keys"], [])
            self.assertEqual(view["group_state"], "none")
            self.assertEqual(view["merged"]["count"], 0)

            # Import build B's catalog and add a build B group; only it applies.
            lines_b = [("beta.c", 7, "beta=%u"), ("beta.c", 9, "gamma=%u")]
            self.install_catalog(build=self.other_build, artifact=self.other_artifact, lines=lines_b)
            key_b1 = site_key_for("beta.c", 7)
            self.install_groups(
                group("ga1", "A 速度", [self.keys[1]], period=20, order=0, build_id=self.build),
                group("ga2", "A 转向", [self.keys[3]], period=30, order=1, build_id=self.build),
                group("gb1", "B 速度", [key_b1], period=15, alarm=True, order=2,
                      build_id=self.other_build),
            )
            await self.service._apply(self.unit)
            self.assertEqual(self.stub.log_calls[-1],
                             [(file_key("beta.c"), 7, 1, 15, True)])
            view = self.view()
            self.assertEqual(view["build_id"], self.other_build)
            self.assertEqual([site["key"] for site in view["sites"]],
                             [site_key_for("beta.c", 7), site_key_for("beta.c", 9)])
            self.assertEqual([g["id"] for g in view["groups"]], ["gb1"])
            self.assertEqual(view["group_sites"], [1])
            self.assertEqual(view["group_state"], "ready")
            self.assertEqual(view["active"], [1])
            self.assertEqual(view["merged"]["sites"]["1"]["period_ms"], 15)
            self.assertTrue(view["merged"]["sites"]["1"]["alarm"])

        asyncio.run(scenario())

    def test_session_change_reapplies_and_drops_old_session_temporary(self):
        async def scenario():
            self.install_catalog()
            self.install_groups(group("g1", "速度环", [self.keys[1], self.keys[2]], period=20))
            await self.service._apply(self.unit)
            self.assertEqual(self.stub.log_calls[-1], [
                (file_key("main.c"), 10, 1, 20, False),
                (file_key("main.c"), 20, 2, 20, False),
            ])
            actor = ("local", "temp-client")
            await self.service.change(self.unit, actor, {
                "action": "select", "sites": [3], "period_ms": 5, "alarm": True,
                "session_id": self.stub.session,
            })
            self.assertEqual(len(self.stub.log_calls[-1]), 3)

            self.stub.session = "session-2"
            self.stub.boot_id = "boot-2"
            self.stub.log_rules = []
            await self.service._apply(self.unit)
            # New session must receive the group rules again, without the old
            # session's temporary request.
            self.assertEqual(self.stub.log_calls[-1], [
                (file_key("main.c"), 10, 1, 20, False),
                (file_key("main.c"), 20, 2, 20, False),
            ])
            self.assertEqual(len(self.stub.log_calls), 3)
            view = self.view(actor)
            self.assertEqual(view["session_id"], "session-2")
            self.assertEqual(view["temporary"], [])
            self.assertIsNone(view["temporary_rules"])
            self.assertEqual(view["active"], [1, 2])
            self.assertEqual(view["group_sites"], [1, 2])
            self.assertEqual(set(view["merged"]["sites"]), {"1", "2"})
            self.assertIn(("dev", "session-1", ("shared",)), self.service.temporary)

            # A session change with unchanged rules still re-applies them.
            self.stub.session = "session-3"
            self.stub.log_rules = []
            await self.service._apply(self.unit)
            self.assertEqual(len(self.stub.log_calls), 4)
            self.assertEqual(self.stub.log_calls[-1], [
                (file_key("main.c"), 10, 1, 20, False),
                (file_key("main.c"), 20, 2, 20, False),
            ])
            self.assertEqual(self.view()["active"], [1, 2])

        asyncio.run(scenario())


class WorkbenchGroupIntegrationTests(LogGroupTestCase):
    def test_groups_apply_command_is_picked_up_by_run_loop(self):
        async def scenario():
            self.install_catalog()
            task = asyncio.create_task(self.service.run())
            try:
                async def command(action, **fields):
                    fields.setdefault("request_id", f"req-{action}-{time.monotonic_ns()}")
                    fields.setdefault("client_id", "client-1")
                    fields.setdefault("device_id", "dev")
                    fields.setdefault("session_id", self.stub.session)
                    fields["base_revision"] = self.bench.config["revision"]
                    return await self.bench.change({"action": action, **fields}, principal="local")

                await command("scheme_create", name="方案")
                await command("scheme_load", name="方案")
                first = [
                    group("g1", "速度环", [self.keys[1], self.keys[3]], period=20, order=0),
                    group("g2", "转向", [self.keys[1], self.keys[5]], period=5, alarm=True, order=1),
                ]
                await command("groups_apply", scheme="方案", groups=first, base_groups_revision=0)
                self.assertTrue(await wait_until(lambda: len(self.stub.log_calls) >= 1))
                self.assertEqual(self.stub.log_calls[0], [
                    (file_key("main.c"), 10, 1, 5, True),
                    (file_key("control.c"), 30, 3, 20, False),
                    (file_key("sensor.c"), 50, 5, 5, True),
                ])
                self.assertEqual(self.bench.config["active_scheme"], "方案")
                self.assertEqual([g["id"] for g in self.bench.config["schemes"]["方案"]["groups"]["dev"]],
                                 ["g1", "g2"])
                self.assertEqual(self.bench.config["groups_revision"], 1)

                await command("groups_apply", scheme="方案", groups=[first[0]], base_groups_revision=1)
                self.assertTrue(await wait_until(lambda: len(self.stub.log_calls) >= 2))
                self.assertEqual(self.stub.log_calls[-1], [
                    (file_key("main.c"), 10, 1, 20, False),
                    (file_key("control.c"), 30, 3, 20, False),
                ])
                self.assertEqual(self.bench.config["groups_revision"], 2)
                view = self.view(("local", "client-1"))
                self.assertEqual(view["active"], [1, 3])
                self.assertEqual([g["id"] for g in view["groups"]], ["g1"])
                self.assertEqual(set(view["merged"]["sites"]), {"1", "3"})
                demand = self.bench.demand_view(self.unit)["log_sites"]
                self.assertEqual(set(demand), {self.keys[1], self.keys[3]})
                self.assertEqual(demand[self.keys[1]]["period_ms"], 20)
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

        asyncio.run(scenario())


class LogServiceHttpTests(unittest.TestCase):
    def test_demo_http_view_exposes_keys_and_temporary_merge(self):
        with tempfile.TemporaryDirectory() as temp:
            app = create_app(Settings(mode="host", data_dir=Path(temp) / "demo", demo=True))
            with TestClient(app) as client:
                workspace = client.get("/api/v1/workspace").json()
                device = workspace["devices"][0]
                device_id, session = device["device_id"], device["session_id"]
                key = f"{file_key('demo.c')}:1"

                response = client.get("/api/v1/logs", params={"device_id": device_id, "client_id": "cli-1"})
                self.assertEqual(response.status_code, 200, response.text)
                view = response.json()
                self.assertEqual(view["sites"][0]["key"], key)
                self.assertEqual(view["active"], [])
                self.assertEqual(view["rules"], [])
                self.assertNotIn("persistent", view)
                self.assertEqual(view["temporary"], [])
                self.assertEqual(view["groups"], [])
                self.assertEqual(view["group_sites"], [])
                self.assertEqual(view["group_keys"], [])
                self.assertEqual(view["group_state"], "none")
                self.assertEqual(view["merged"], {"count": 0, "limit": LOG_CAPACITY,
                                                  "over_limit": False, "sites": {}})
                self.assertTrue(view["online"])
                self.assertTrue(view["supported"])
                self.assertIsNone(view["temporary_rules"])
                self.assertNotIn("schemes", view)

                payload = {"action": "select", "client_id": "cli-1", "device_id": device_id,
                           "session_id": session, "sites": [1], "period_ms": 20, "alarm": True}
                response = client.post("/api/v1/logs", json=payload)
                self.assertEqual(response.status_code, 200, response.text)
                body = response.json()
                self.assertEqual(body["temporary"], [1])
                self.assertEqual(body["active"], [1])
                self.assertEqual(body["rules"], [[file_key("demo.c"), 1, 1, 20, True]])
                self.assertEqual(body["merged"]["count"], 1)
                self.assertEqual(body["merged"]["sites"]["1"]["key"], key)
                self.assertEqual(body["merged"]["sites"]["1"]["period_ms"], 20)
                self.assertEqual(body["merged"]["sites"]["1"]["sources"][0]["kind"], "temporary")
                self.assertEqual(body["group_sites"], [])
                self.assertNotIn("persistent", body)
                self.assertIsNotNone(body["temporary_rules"])
                self.assertEqual(body["temporary_rules"]["sites"], [1])

                payload["sites"] = []
                response = client.post("/api/v1/logs", json=payload)
                self.assertEqual(response.status_code, 200, response.text)
                body = response.json()
                self.assertEqual(body["temporary"], [])
                self.assertEqual(body["active"], [])
                self.assertEqual(body["rules"], [])
                self.assertEqual(body["merged"]["count"], 0)
                self.assertIsNone(body["temporary_rules"])


class FailingRemoteLog(RemoteTransport):
    """Remote device whose log proxy call fails like an unreachable Edge."""

    def __init__(self, error):
        self.error = error
        self.online = True
        self.session = "remote-session"
        self.build_id = "b" * 32
        self.snapshot = {"revision": 1}
        self.remote = {"device_id": "mcu-remote-1"}
        self.protocol = 2
        self.slots = 8
        self.min_period = 1
        self.generation = 1
        self.index = None
        self.counters = {}

    async def request(self, method, route, **kwargs):
        raise self.error


class RemoteLogProxyTests(unittest.TestCase):
    """A Host forwarding logs must map remote transport failures, not leak 500."""

    def test_remote_log_transport_errors_return_409_for_get_and_post(self):
        cases = [
            httpx.ConnectTimeout("timed out"),
            httpx.ConnectTimeout(""),  # httpx's real timeout str is empty
            httpx.ConnectError("connection refused"),
            httpx.RemoteProtocolError("Server disconnected without sending a response."),
        ]
        for error in cases:
            with self.subTest(error=type(error).__name__):
                with tempfile.TemporaryDirectory() as temp:
                    app = create_app(Settings(mode="host", data_dir=Path(temp) / "host",
                                              demo=False, pairing={}, edge_id=""))
                    with TestClient(app, raise_server_exceptions=False) as client:
                        app.state.bench.add_device("edge-log", "远端车", FailingRemoteLog(error))
                        response = client.get("/api/v1/logs", params={
                            "device_id": "edge-log", "client_id": "cli-1"})
                        self.assertEqual(response.status_code, 409, response.text)
                        detail = response.json()["detail"]
                        self.assertIn("远端日志网关不可达", detail)
                        if str(error):
                            self.assertIn(str(error), detail)
                        else:
                            self.assertIn("连接超时", detail)

                        response = client.post("/api/v1/logs", json={
                            "action": "renew", "client_id": "cli-1", "device_id": "edge-log",
                            "session_id": "remote-session",
                        })
                        self.assertEqual(response.status_code, 409, response.text)
                        detail = response.json()["detail"]
                        self.assertIn("远端日志网关不可达", detail)
                        if str(error):
                            self.assertIn(str(error), detail)
                        else:
                            self.assertIn("连接超时", detail)


if __name__ == "__main__":
    unittest.main()
