"""HTTP tests for the variable-annotation ``APIRouter``.

Every test builds an isolated FastAPI app, a temporary ``Store``/SQLite file
packs it with ``AnnotationHttpCase.make_app`` and a ``TestClient``.  ``app.py``/
``workbench.py`` are not launched as an application here.  Auth is a tiny fake
with the same call shape as ``app.require_edit`` (selected by ``X-Test-Role``:
``local``, ``alice``, ``anonymous``, ``unauthorized``); no real pairing token,
serial port, network, E18 firmware, MCP tool, Codex client or LLM is involved.

Only this router and its error mapping are claimed as covered here.  Wiring
into the main app, MCP and the front end is owned by parallel subtasks and is
covered by their own tests (see docs/变量标注HTTP接入.md); this file exercises
the router in isolation with an injected fake ``require_edit``.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import gc
import hashlib
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
import warnings
from pathlib import Path

warnings.filterwarnings(
    "ignore", message=r"Using `httpx` with `starlette\.testclient` is deprecated.*",
)
from fastapi import FastAPI, HTTPException  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "gateway") not in sys.path:
    sys.path.insert(0, str(ROOT / "gateway"))

from smartcar_debug.annotation_routes import (  # noqa: E402
    DEFAULT_PREFIX,
    MAX_ANNOTATION_BODY_BYTES,
    MAX_SUGGEST_BODY_BYTES,
    create_annotation_router,
)
from smartcar_debug.annotations import (  # noqa: E402
    MAX_LIMIT,
    MAX_SOURCE_TEXT,
    META_TABLE,
    RECORD_KEYS,
    REVISION_TABLE,
    TABLE,
    TAG_TABLE,
    VariableAnnotations,
    suggest_from_source,
)
from smartcar_debug.index import digest  # noqa: E402
from smartcar_debug.store import Store  # noqa: E402


def variable_key(build_id, name):
    return hashlib.sha256(f"{build_id}:{name}".encode("utf-8")).hexdigest()[:32]


BUILD_A = "a" * 32
BUILD_B = "b" * 32
LEFT = variable_key(BUILD_A, "speed_left")
RIGHT = variable_key(BUILD_A, "speed_right")
BATTERY = variable_key(BUILD_A, "battery_voltage")
MODE = variable_key(BUILD_A, "drive_mode")
KP = variable_key(BUILD_A, "speed_pid.kp")
ORPHAN = "f" * 32

SPECS = (
    ("speed_left", "control/speed_control.c", "float", "float"),
    ("speed_right", "control/speed_control.c", "float", "float"),
    ("battery_voltage", "sensor/battery.c", "float", "float"),
    ("drive_mode", "control/mode.c", "mode_t", "unsigned"),
    ("speed_pid.kp", "control/pid.c", "float", "float"),
)

SUGGEST_VAR = {
    "key": LEFT, "name": "speed_left", "file": "control/speed_control.c",
    "type_name": "float", "line": 3, "build_id": BUILD_A,
}
SUGGEST_SOURCE = (
    "// 左轮实际速度\n"
    "// 单位: m/s\n"
    "// 范围: -5~5\n"
    "float speed_left = 0.0f;\n"
)
SUGGEST_SOURCE_ADOPT = (
    "// 左轮实际速度，单位 m/s，范围 -5~5\n"
    "float speed_left = 0.0f; // 左轮速度\n"
)

_UNSET = object()


def make_index(build_id, specs=SPECS):
    variables = []
    for position, (name, file_name, type_name, encoding) in enumerate(specs):
        variables.append({
            "key": variable_key(build_id, name), "name": name, "file": file_name,
            "unit": "", "scope": "global", "line": position + 1,
            "address": 0x20000000 + position * 4, "size": 4, "encoding": encoding,
            "type_name": type_name, "section": ".data",
            "writable": True, "readable": True,
        })
    document = {
        "format": 1, "parser": 1,
        "artifact": hashlib.sha256(("artifact:" + build_id).encode()).hexdigest(),
        "build_id": build_id, "arch": "EM_ARM", "bits": 32, "endian": "little",
        "variables": variables,
    }
    document["digest"] = digest(document)
    return document


class FakeClock:
    def __init__(self, start=1_700_000_000_000):
        self.value = start

    def __call__(self):
        return self.value

    def advance(self, ms=1):
        self.value += ms
        return self.value


def make_auth():
    """Fake of ``app.require_edit``, selected by the ``X-Test-Role`` header.

    * local (default): ``require_edit`` -> ``"local"``
    * alice: paired identity -> ``"alice"``; can read and write
    * anonymous: ``require_edit`` denies everything with 403
    * unauthorized: ``require_edit`` raises 401 (status pass-through test)

    There is no read principal / read guard anymore: every route (reads
    included) goes through this single callable.
    """

    def require_edit(request):
        role = request.headers.get("x-test-role", "local")
        if role == "local":
            return "local"
        if role == "alice":
            return "alice"
        if role == "anonymous":
            raise HTTPException(403, "当前连接只允许查看")
        if role == "unauthorized":
            raise HTTPException(401, "未认证")
        raise HTTPException(403, "未知测试角色")

    return require_edit


def headers_for(role):
    return {} if role in (None, "local") else {"X-Test-Role": role}


@contextmanager
def swapped(obj, name, value):
    """Temporarily replace one attribute on an instance (restores class lookup)."""

    had = name in vars(obj)
    original = getattr(obj, name)
    setattr(obj, name, value)
    try:
        yield
    finally:
        if had:
            setattr(obj, name, original)
        else:
            delattr(obj, name)


class AnnotationHttpCase(unittest.TestCase):
    """Common fixture: temp Store + index + VariableAnnotations + TestClient."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.temp_path = Path(temporary.name)
        self.addCleanup(self._cleanup_directory, temporary)
        self.store = Store(self.temp_path)
        self.store.put("keep", {"hello": "world"})
        for build in (BUILD_A, BUILD_B):
            self.store.insert(make_index(build), source="tests")
        self.clock = FakeClock()
        self.annotations = VariableAnnotations(self.store, clock=self.clock)
        self.addCleanup(self._close_store)
        self.app, self.client = self.make_app()
        self.core_before = self.core_snapshot()

    @staticmethod
    def _cleanup_directory(temporary):
        # Windows may still hold a SQLite handle while an AnyIO worker exits.
        for delay in (0.05, 0.1, 0.2, 0.4):
            try:
                temporary.cleanup()
                return
            except PermissionError:
                time.sleep(delay)
                gc.collect()
        temporary.cleanup()  # Surface persistent locks.

    def _close_store(self):
        try:
            self.annotations.close()
        except sqlite3.Error:
            pass
        try:
            self.store.db.close()
        except sqlite3.Error:
            pass
        # Companion connections created in TestClient/anyio threads are closed
        # when those threads end; collect them before TemporaryDirectory cleanup
        # (on Windows an uncollected sqlite connection keeps the file locked).
        gc.collect()

    # -- app / client builders -------------------------------------------------

    def make_app(self, *, annotations=_UNSET, require_edit=None, **options):
        """Build an isolated FastAPI app with the router and return (app, client).

        Tests may create extra apps (custom limits, auth or data-layer source);
        each client is closed before the fixture's store/temp directory.
        """

        if annotations is _UNSET:
            annotations = self.annotations
        if require_edit is None:
            require_edit = make_auth()
        app = FastAPI()
        app.include_router(create_annotation_router(
            annotations, require_edit=require_edit,
            **options,
        ))
        client = TestClient(app, raise_server_exceptions=False)
        client.__enter__()
        self.addCleanup(client.__exit__, None, None, None)
        return app, client

    # -- URL / record helpers ---------------------------------------------------

    def url(self, var_key=None, *, build_id=BUILD_A, suffix=""):
        key = variable_key(build_id, "speed_left") if var_key is None else var_key
        return f"{DEFAULT_PREFIX}/{build_id}/{key}{suffix}"

    def record(self, var_key=None, *, build_id=BUILD_A, **overrides):
        if var_key is None:
            var_key = variable_key(build_id, "speed_left")
        record = {
            "build_id": build_id,
            "var_key": var_key,
            "display_name": "左轮实际速度",
            "description": "左侧编码器测量的实际轮速，前进为正",
            "unit": "m/s",
            "range": {"min": -5, "max": 5},
            "enum_labels": {"0": "IDLE", "1": "RUN"},
            "tags": ["速度", "左轮"],
            "provenance": "manual",
            "author": "seed-author",
        }
        record.update(overrides)
        return record

    def create(self, var_key=None, *, build_id=BUILD_A, role=None, expected_revision=0,
               client=None, **overrides):
        if var_key is None:
            var_key = variable_key(build_id, "speed_left")
        body = self.record(var_key=var_key, build_id=build_id, **overrides)
        body["expected_revision"] = expected_revision
        target = self.client if client is None else client
        return target.put(self.url(var_key, build_id=build_id), json=body,
                          headers=headers_for(role))

    def get_record(self, var_key=None, *, build_id=BUILD_A, role=None, client=None):
        target = self.client if client is None else client
        return target.get(self.url(var_key, build_id=build_id), headers=headers_for(role))

    def route_requests(self, var_key=None):
        """Return ``(method, url, json-or-None)`` for all 9 routes on ``var_key``."""

        return [
            ("GET", DEFAULT_PREFIX, None),
            ("GET", self.url(var_key), None),
            ("GET", self.url(var_key, suffix="/revisions"), None),
            ("PUT", self.url(var_key), {"display_name": "x", "expected_revision": 0}),
            ("POST", self.url(var_key), {"display_name": "x", "expected_revision": 0}),
            ("DELETE", self.url(var_key), {"expected_revision": 0}),
            ("POST", self.url(var_key, suffix="/restore"), {"revision": 1}),
            ("POST", DEFAULT_PREFIX + "/suggestions",
             {"var": {"name": "a"}, "source_text": ""}),
            ("POST", DEFAULT_PREFIX + "/suggest",
             {"var": {"name": "a"}, "source_text": ""}),
        ]

    # -- DB helpers -------------------------------------------------------------

    def count(self, table):
        return self.store.db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]

    def counts(self):
        return {table: self.count(table) for table in (TABLE, TAG_TABLE, REVISION_TABLE, META_TABLE)}

    def core_snapshot(self):
        state = self.store.db.execute("SELECT key, value FROM state ORDER BY key").fetchall()
        indexes = self.store.db.execute(
            "SELECT digest, artifact, parser, build_id, body, source FROM idx ORDER BY digest"
        ).fetchall()
        return state, indexes


# ---------------------------------------------------------------------------
# GET /api/v1/annotations : list / search / filters / pagination
# ---------------------------------------------------------------------------

class ListAndSearchHttpTests(AnnotationHttpCase):
    def keys_for(self, **params):
        response = self.client.get(DEFAULT_PREFIX, params=params)
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body["total"], len(body["items"]))
        return {item["annotation"]["var_key"] for item in body["items"]}

    def test_list_empty_envelope(self):
        response = self.client.get(DEFAULT_PREFIX)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json(), {
            "items": [], "total": 0, "limit": 50, "offset": 0, "has_more": False,
        })
        response = self.client.get(DEFAULT_PREFIX, params={"query": "不存在"})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["items"], [])
        self.assertEqual(response.json()["total"], 0)
        self.assertFalse(response.json()["has_more"])

    def test_list_envelope_pagination_and_ordering(self):
        self.create(LEFT, display_name="甲")
        self.clock.advance(10)
        self.create(RIGHT, display_name="乙")
        self.clock.advance(10)
        self.create(MODE, display_name="丙")

        response = self.client.get(DEFAULT_PREFIX, params={"limit": 2})
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(set(body), {"items", "total", "limit", "offset", "has_more"})
        self.assertEqual(body["total"], 3)
        self.assertEqual(body["limit"], 2)
        self.assertEqual(body["offset"], 0)
        self.assertTrue(body["has_more"])
        self.assertEqual([item["annotation"]["display_name"] for item in body["items"]], ["丙", "乙"])
        for item in body["items"]:
            self.assertEqual(set(item), {"annotation", "variable"})
            self.assertEqual(set(item["annotation"]), set(RECORD_KEYS))
            self.assertIsInstance(item["variable"], dict)

        second = self.client.get(DEFAULT_PREFIX, params={"limit": 2, "offset": 2}).json()
        self.assertEqual([item["annotation"]["display_name"] for item in second["items"]], ["甲"])
        self.assertEqual(second["total"], 3)
        self.assertEqual(second["offset"], 2)
        self.assertFalse(second["has_more"])
        self.assertEqual(second["items"][0]["variable"], {
            "key": LEFT, "name": "speed_left", "file": "control/speed_control.c",
            "type_name": "float", "scope": "global", "line": 1,
        })

        default = self.client.get(DEFAULT_PREFIX).json()
        self.assertEqual((default["limit"], default["offset"]), (50, 0))
        self.assertEqual(default["total"], 3)

    def test_list_query_hits_display_description_tags_enum_unit_and_and(self):
        self.create(LEFT)
        self.create(
            RIGHT, display_name="右轮实际速度", description="右侧编码器测量的实际轮速",
            unit="rpm", enum_labels={"0": "IDLE", "2": "故障"}, tags=["速度", "右轮"],
        )
        self.create(
            MODE, display_name="驾驶模式", description="当前驾驶模式", unit=None,
            enum_labels={"0": "遥控模式", "1": "自动"}, tags=["模式"], range=None,
        )

        cases = [
            ("左轮", {LEFT}),
            ("编码器", {LEFT, RIGHT}),
            ("速度", {LEFT, RIGHT}),
            ("故障", {RIGHT}),
            ("m/s", {LEFT}),
            ("遥控", {MODE}),
            ("驾驶", {MODE}),
            ("右轮 编码器", {RIGHT}),
            ("右轮 m/s", set()),
            ("不存在的词", set()),
        ]
        for query, expected in cases:
            with self.subTest(query=query):
                self.assertEqual(self.keys_for(query=query), expected)
        self.assertEqual(self.keys_for(q="左轮"), {LEFT})

    def test_list_tag_and_provenance_filters(self):
        self.create(LEFT, tags=["速度", "左轮"])
        self.create(
            RIGHT, display_name="右轮实际速度", tags=["速度", "右轮", "CAN"],
            provenance="imported",
        )
        self.create(
            MODE, display_name="驾驶模式", tags=["模式"], enum_labels={"0": "遥控"},
            range=None, provenance="code-ai", confidence=0.5,
        )

        self.assertEqual(self.keys_for(tag="速度"), {LEFT, RIGHT})
        self.assertEqual(self.keys_for(tag=" 速度 "), {LEFT, RIGHT})
        self.assertEqual(self.keys_for(tag="can"), {RIGHT})
        self.assertEqual(self.keys_for(tag="速"), set())
        self.assertEqual(self.keys_for(tag="速度", provenance="imported"), {RIGHT})
        self.assertEqual(self.keys_for(provenance="manual"), {LEFT})
        self.assertEqual(self.keys_for(provenance="code-ai"), {MODE})
        self.assertEqual(self.keys_for(provenance="imported"), {RIGHT})

        for params in ({"provenance": "robot"}, {"tag": ""}, {"tag": "   "}):
            with self.subTest(params=params):
                response = self.client.get(DEFAULT_PREFIX, params=params)
                self.assertEqual(response.status_code, 422, response.text)

    def test_list_build_filter_and_cross_build_isolation(self):
        self.create(LEFT)
        self.create(build_id=BUILD_B, display_name="B 版左轮")

        in_a = self.client.get(DEFAULT_PREFIX, params={"build_id": BUILD_A}).json()
        self.assertEqual(in_a["total"], 1)
        self.assertEqual(in_a["items"][0]["annotation"]["var_key"], LEFT)
        self.assertEqual(in_a["items"][0]["annotation"]["build_id"], BUILD_A)
        in_b = self.client.get(DEFAULT_PREFIX, params={"build_id": BUILD_B}).json()
        self.assertEqual(in_b["total"], 1)
        self.assertEqual(in_b["items"][0]["annotation"]["var_key"], variable_key(BUILD_B, "speed_left"))
        self.assertEqual(in_b["items"][0]["annotation"]["build_id"], BUILD_B)
        self.assertEqual(in_b["items"][0]["annotation"]["display_name"], "B 版左轮")
        both = self.client.get(DEFAULT_PREFIX).json()
        self.assertEqual(both["total"], 2)
        self.assertEqual({item["annotation"]["build_id"] for item in both["items"]}, {BUILD_A, BUILD_B})

    def test_list_file_filter_uses_readonly_index_metadata(self):
        self.create(LEFT)
        self.create(BATTERY, display_name="电池电压", unit="V", range={"max": 30})
        self.create(ORPHAN, display_name="孤儿标注")

        def keys_for_file(value):
            response = self.client.get(DEFAULT_PREFIX, params={"file": value})
            self.assertEqual(response.status_code, 200, response.text)
            return response.json(), {item["annotation"]["var_key"] for item in response.json()["items"]}

        body, keys = keys_for_file("speed_control")
        self.assertEqual(keys, {LEFT})
        self.assertEqual(body["total"], 1)
        variable = body["items"][0]["variable"]
        self.assertEqual(set(variable), {"key", "name", "file", "type_name", "scope", "line"})
        self.assertEqual(variable["file"], "control/speed_control.c")
        self.assertEqual(variable["type_name"], "float")
        self.assertEqual(keys_for_file("CONTROL/SPEED_CONTROL.C")[1], {LEFT})
        self.assertEqual(keys_for_file("control\\speed_control.c")[1], {LEFT})
        self.assertEqual(keys_for_file("sensor")[1], {BATTERY})
        self.assertEqual(keys_for_file("not-there")[1], set())

        all_items = self.client.get(DEFAULT_PREFIX).json()["items"]
        by_key = {item["annotation"]["var_key"]: item for item in all_items}
        self.assertIsNone(by_key[ORPHAN]["variable"])
        self.assertEqual(by_key[LEFT]["variable"]["name"], "speed_left")

    def test_list_var_key_filter_keeps_total_and_pagination_correct(self):
        self.create(LEFT)
        self.create(build_id=BUILD_B, display_name="B 版左轮")
        self.create(RIGHT, display_name="右轮实际速度", tags=["右轮"])
        self.create(ORPHAN, display_name="孤儿标注")
        self.create(ORPHAN, build_id=BUILD_B, display_name="B 版孤儿")

        response = self.client.get(DEFAULT_PREFIX, params={"var_key": LEFT})
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body["total"], 1)
        self.assertFalse(body["has_more"])
        self.assertEqual(len(body["items"]), 1)
        self.assertEqual(body["items"][0]["annotation"]["var_key"], LEFT)
        self.assertEqual(body["items"][0]["variable"]["name"], "speed_left")

        b_key = variable_key(BUILD_B, "speed_left")
        b_only = self.client.get(DEFAULT_PREFIX, params={"var_key": b_key, "build_id": BUILD_B}).json()
        self.assertEqual(b_only["total"], 1)
        self.assertEqual(b_only["items"][0]["annotation"]["build_id"], BUILD_B)
        self.assertEqual(b_only["items"][0]["annotation"]["var_key"], b_key)

        self.assertEqual(self.keys_for(var_key=LEFT, query="B 版"), set())
        self.assertEqual(self.keys_for(var_key=b_key, query="B 版"), {b_key})
        self.assertEqual(self.keys_for(var_key=RIGHT), {RIGHT})
        self.assertEqual(self.keys_for(var_key="0" * 32), set())

        first = self.client.get(DEFAULT_PREFIX, params={"var_key": ORPHAN, "limit": 1}).json()
        self.assertEqual(first["total"], 2)
        self.assertEqual(len(first["items"]), 1)
        self.assertTrue(first["has_more"])
        self.assertEqual(first["items"][0]["annotation"]["var_key"], ORPHAN)
        second = self.client.get(DEFAULT_PREFIX, params={"var_key": ORPHAN, "limit": 1, "offset": 1}).json()
        self.assertEqual(second["total"], 2)
        self.assertEqual(len(second["items"]), 1)
        self.assertFalse(second["has_more"])
        self.assertEqual(second["items"][0]["annotation"]["var_key"], ORPHAN)
        self.assertNotEqual(first["items"][0]["annotation"]["build_id"],
                            second["items"][0]["annotation"]["build_id"])

        self.assertEqual(self.client.get(DEFAULT_PREFIX).json()["total"], 5)
        for bad in ("", "a b", "a" * 257):
            with self.subTest(var_key=bad[:12]):
                error = self.client.get(DEFAULT_PREFIX, params={"var_key": bad})
                self.assertEqual(error.status_code, 422, error.text)

    def test_list_query_and_q_alias(self):
        self.create(LEFT)
        self.assertEqual(self.keys_for(query="左轮"), {LEFT})
        self.assertEqual(self.keys_for(q="左轮"), {LEFT})
        self.assertEqual(self.keys_for(query="左轮", q="左轮"), {LEFT})
        self.assertEqual(self.keys_for(query=""), {LEFT})
        self.assertEqual(self.keys_for(q=""), {LEFT})
        conflict = self.client.get(DEFAULT_PREFIX, params={"query": "左轮", "q": "右轮"})
        self.assertEqual(conflict.status_code, 422, conflict.text)
        self.assertIn("query 与 q", conflict.json()["detail"])

    def test_list_page_and_filter_validation_422(self):
        self.create(LEFT)
        cases = [
            ({"limit": 0}, "limit 必须是 1–500 的整数"),
            ({"limit": MAX_LIMIT + 1}, "limit 必须是 1–500 的整数"),
            ({"offset": -1}, "offset 必须是非负整数"),
            ({"build_id": ""}, "build_id 必须是非空字符串"),
            ({"tag": ""}, "tag 必须是非空字符串"),
            ({"file": ""}, "file 必须是非空字符串或 null"),
            ({"provenance": "robot"}, "provenance"),
            ({"query": "x" * 1001}, "query 超过 1000 字符限制"),
        ]
        for params, fragment in cases:
            with self.subTest(params=list(params)):
                response = self.client.get(DEFAULT_PREFIX, params=params)
                self.assertEqual(response.status_code, 422, response.text)
                self.assertIn(fragment, response.json()["detail"])
        # FastAPI itself rejects non-integers before the handler runs.
        for params in ({"limit": "abc"}, {"offset": "abc"}):
            response = self.client.get(DEFAULT_PREFIX, params=params)
            self.assertEqual(response.status_code, 422, response.text)
        self.assertEqual(self.count(TABLE), 1)
        self.assertEqual(self.count(REVISION_TABLE), 1)

    def test_list_var_key_filter_pushes_down_and_paginates_beyond_one_search_page(self):
        # MAX_LIMIT (500) is the data layer's page cap.  501 direct writes make
        # the target land on the second page of an unfiltered search(); the
        # route must push var_key down into that single native search call
        # (no MAX_LIMIT scan loop) and still find it with the real total.
        for index in range(MAX_LIMIT):
            self.annotations.upsert({
                "build_id": BUILD_A, "var_key": f"{index:032x}",
                "display_name": f"批量变量 {index}",
            })
        target = "f" * 32
        self.annotations.upsert({"build_id": BUILD_A, "var_key": target, "display_name": "分页目标"})

        calls = []
        original_search = self.annotations.search

        def spy(*args, **kwargs):
            calls.append((args, dict(kwargs)))
            return original_search(*args, **kwargs)

        with swapped(self.annotations, "search", spy):
            response = self.client.get(DEFAULT_PREFIX, params={"var_key": target})
            self.assertEqual(response.status_code, 200, response.text)
            body = response.json()
            self.assertEqual(body["total"], 1)
            self.assertEqual(len(body["items"]), 1)
            self.assertEqual(body["items"][0]["annotation"]["var_key"], target)
            self.assertEqual(body["items"][0]["annotation"]["display_name"], "分页目标")
            self.assertFalse(body["has_more"])
            # Exactly one search() call, with var_key pushed down and the
            # caller's page window (not a MAX_LIMIT scan loop).
            self.assertEqual(len(calls), 1)
            args, kwargs = calls[0]
            self.assertEqual(args, (None,))
            self.assertEqual(kwargs["var_key"], target)
            self.assertEqual((kwargs["limit"], kwargs["offset"]), (50, 0))
            self.assertIsNone(kwargs["build_id"])
            self.assertIsNone(kwargs["tag"])
            self.assertIsNone(kwargs["file"])
            self.assertIsNone(kwargs["provenance"])

            # An explicit page window is forwarded unchanged in one call too.
            calls.clear()
            paged = self.client.get(
                DEFAULT_PREFIX, params={"var_key": target, "limit": 7, "offset": 3},
            )
            self.assertEqual(paged.status_code, 200, paged.text)
            self.assertEqual(len(calls), 1)
            kwargs = calls[0][1]
            self.assertEqual(
                (kwargs["var_key"], kwargs["limit"], kwargs["offset"]), (target, 7, 3),
            )
            self.assertEqual(
                (paged.json()["total"], paged.json()["items"], paged.json()["has_more"]),
                (1, [], False),
            )

        # Query + var_key are combined natively in the same single call.
        calls.clear()
        with swapped(self.annotations, "search", spy):
            self.assertEqual(self.keys_for(var_key=target, query="分页目标"), {target})
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][1]["var_key"], target)
        self.assertEqual(calls[0][0], ("分页目标",))

        unfiltered = self.client.get(DEFAULT_PREFIX, params={"limit": MAX_LIMIT}).json()
        self.assertEqual(unfiltered["total"], MAX_LIMIT + 1)
        self.assertEqual(len(unfiltered["items"]), MAX_LIMIT)
        self.assertTrue(unfiltered["has_more"])
        empty = self.client.get(DEFAULT_PREFIX, params={"var_key": "e" * 32}).json()
        self.assertEqual((empty["total"], empty["items"], empty["has_more"]), (0, [], False))
        # var_key is validated by the data layer (same key rules as path keys).
        for bad in ("", "   ", "a b", "a" * 257):
            with self.subTest(bad=bad[:12]):
                rejected = self.client.get(DEFAULT_PREFIX, params={"var_key": bad})
                self.assertEqual(rejected.status_code, 422, rejected.text)
                self.assertIsInstance(rejected.json()["detail"], str)

    def test_list_var_key_filter_paginates_shared_key_across_builds_without_duplicates(self):
        # The same var_key may exist in several builds; the native filter must
        # paginate the full filtered set with a stable total and no duplicates.
        key = "d" * 32
        builds = []
        for index in range(7):
            build = f"shared-build-{index:02d}"
            builds.append(build)
            self.annotations.upsert({
                "build_id": build, "var_key": key,
                "display_name": f"同名变量 {index}",
                "tags": ["group-even" if index % 2 == 0 else "group-odd"],
            })
            self.clock.advance(1)

        seen = []
        for offset in range(0, 7, 2):
            response = self.client.get(
                DEFAULT_PREFIX, params={"var_key": key, "limit": 2, "offset": offset},
            )
            self.assertEqual(response.status_code, 200, response.text)
            body = response.json()
            expected_len = min(2, 7 - offset)
            self.assertEqual(body["total"], 7)
            self.assertEqual(body["limit"], 2)
            self.assertEqual(body["offset"], offset)
            self.assertEqual(len(body["items"]), expected_len)
            self.assertEqual(body["has_more"], offset + expected_len < 7)
            for item in body["items"]:
                self.assertEqual(item["annotation"]["var_key"], key)
                seen.append(item["annotation"]["build_id"])
        self.assertEqual(len(seen), 7)
        self.assertEqual(len(set(seen)), 7)
        self.assertEqual(set(seen), set(builds))

        # Combinations still apply before paging: var_key + tag, var_key + build.
        even = self.client.get(
            DEFAULT_PREFIX, params={"var_key": key, "tag": "group-even"},
        ).json()
        self.assertEqual(even["total"], 4)
        self.assertEqual(
            {item["annotation"]["build_id"] for item in even["items"]},
            {f"shared-build-{index:02d}" for index in range(0, 7, 2)},
        )
        even_page = self.client.get(
            DEFAULT_PREFIX, params={"var_key": key, "tag": "group-even", "limit": 2, "offset": 2},
        ).json()
        self.assertEqual(even_page["total"], 4)
        self.assertEqual(len(even_page["items"]), 2)
        self.assertFalse(even_page["has_more"])
        one = self.client.get(
            DEFAULT_PREFIX,
            params={"var_key": key, "build_id": "shared-build-03", "limit": 2},
        ).json()
        self.assertEqual(one["total"], 1)
        self.assertEqual(one["items"][0]["annotation"]["build_id"], "shared-build-03")
        self.assertEqual(one["items"][0]["annotation"]["display_name"], "同名变量 3")

    def test_list_var_key_filter_is_one_consistent_snapshot_under_concurrent_inserts(self):
        # A writer inserts more rows with the same var_key while a reader keeps
        # requesting the filtered list.  Because the native filter is evaluated
        # in one search() call under the data-layer lock, every response is an
        # internally consistent snapshot: total == len(items), has_more is
        # false, items are unique and all match the requested var_key.
        key = "c" * 32
        for index in range(8):
            self.annotations.upsert({
                "build_id": f"seed-{index:02d}", "var_key": key,
                "display_name": f"种子 {index}",
            })

        def writer():
            try:
                for index in range(40):
                    self.annotations.upsert({
                        "build_id": f"live-{index:03d}", "var_key": key,
                        "display_name": f"并发 {index}",
                    })
                    time.sleep(0.001)
            finally:
                self.annotations.close()

        observed = []
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(writer)
            while True:
                done = future.done()
                response = self.client.get(
                    DEFAULT_PREFIX, params={"var_key": key, "limit": MAX_LIMIT},
                )
                self.assertEqual(response.status_code, 200, response.text)
                body = response.json()
                self.assertEqual(body["total"], len(body["items"]))
                self.assertFalse(body["has_more"])
                builds = [item["annotation"]["build_id"] for item in body["items"]]
                self.assertEqual(len(builds), len(set(builds)))
                self.assertTrue(all(item["annotation"]["var_key"] == key for item in body["items"]))
                self.assertGreaterEqual(body["total"], 8)
                observed.append(body["total"])
                if done:
                    break
            future.result(timeout=60)

        self.assertTrue(observed)
        self.assertLessEqual(max(observed), 48)
        final = self.client.get(
            DEFAULT_PREFIX, params={"var_key": key, "limit": MAX_LIMIT},
        ).json()
        self.assertEqual(final["total"], 48)
        self.assertEqual(len(final["items"]), 48)
        self.assertFalse(final["has_more"])
        self.assertEqual(
            {item["annotation"]["build_id"] for item in final["items"]},
            {f"seed-{index:02d}" for index in range(8)}
            | {f"live-{index:03d}" for index in range(40)},
        )
        # Rows with other var_keys are never mixed in by the native filter.
        self.annotations.upsert({
            "build_id": "other-build", "var_key": "e" * 32, "display_name": "别的变量",
        })
        after = self.client.get(
            DEFAULT_PREFIX, params={"var_key": key, "limit": MAX_LIMIT},
        ).json()
        self.assertEqual(after["total"], 48)
        self.assertEqual(len(after["items"]), 48)

    def test_list_var_key_filter_stays_exact_while_other_keys_are_written(self):
        # Lead regression: a writer thread directly upserts other records of
        # the same build (one existing key, plus new keys) while the main
        # thread loops GET ?var_key=target&limit=500.  Each round must return
        # exactly [target]: no other key leaks in, no duplicate, nothing lost,
        # total == len(items), has_more false.
        target = LEFT
        self.assertEqual(self.create(target).status_code, 200)
        self.assertEqual(self.create(RIGHT, display_name="右轮实际速度").status_code, 200)
        self.assertEqual(self.create(BATTERY, display_name="电池电压").status_code, 200)
        self.assertEqual(self.create(MODE, display_name="驾驶模式").status_code, 200)

        errors = []

        def writer():
            try:
                for index in range(60):
                    if index % 2:
                        self.annotations.upsert({
                            "build_id": BUILD_A,
                            "var_key": f"{0x1000 + index:032x}",
                            "display_name": f"并发新键 {index}",
                        })
                    else:
                        self.annotations.upsert({
                            "build_id": BUILD_A, "var_key": RIGHT,
                            "description": f"并发改写 {index}",
                        })
                    time.sleep(0.001)
            except Exception as exc:  # pragma: no cover - surfaced below
                errors.append(exc)
            finally:
                self.annotations.close()
                stop.set()

        stop = threading.Event()
        rounds = 0
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(writer)
            while not stop.is_set() or rounds < 1:
                response = self.client.get(
                    DEFAULT_PREFIX, params={"var_key": target, "limit": MAX_LIMIT},
                )
                self.assertEqual(response.status_code, 200, response.text)
                body = response.json()
                keys = [item["annotation"]["var_key"] for item in body["items"]]
                self.assertEqual(keys, [target])
                self.assertEqual(len(keys), 1)
                self.assertEqual(body["total"], 1)
                self.assertFalse(body["has_more"])
                annotation = body["items"][0]["annotation"]
                self.assertEqual(annotation["build_id"], BUILD_A)
                self.assertEqual(annotation["display_name"], "左轮实际速度")
                self.assertEqual(annotation["author"], "local")
                self.assertEqual(annotation["revision"], 1)
                self.assertIsInstance(body["items"][0]["variable"], dict)
                self.assertEqual(body["items"][0]["variable"]["name"], "speed_left")
                rounds += 1
            future.result(timeout=60)
        self.assertEqual(errors, [])
        self.assertGreaterEqual(rounds, 1)

        # The concurrent writer really changed other rows of the same build;
        # the target record is untouched and still the only filtered result.
        self.assertGreaterEqual(self.annotations.get(BUILD_A, RIGHT)["revision"], 2)
        self.assertEqual(self.annotations.get(BUILD_A, LEFT)["revision"], 1)
        self.assertGreater(self.count(TABLE), 4)
        final = self.client.get(
            DEFAULT_PREFIX, params={"var_key": target, "limit": MAX_LIMIT},
        ).json()
        self.assertEqual([item["annotation"]["var_key"] for item in final["items"]], [target])
        self.assertEqual(final["total"], 1)
        self.assertFalse(final["has_more"])

    def test_list_orphan_annotation_variable_is_null(self):
        self.create(ORPHAN, display_name="孤儿标注", tags=["孤儿"])
        response = self.client.get(DEFAULT_PREFIX)
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body["total"], 1)
        self.assertIsNone(body["items"][0]["variable"])
        self.assertEqual(body["items"][0]["annotation"]["var_key"], ORPHAN)
        self.assertEqual(self.keys_for(query="孤儿"), {ORPHAN})
        self.assertEqual(self.keys_for(query="ffff"), {ORPHAN})
        self.assertEqual(self.keys_for(file="control"), set())

    def test_read_endpoints_do_not_write(self):
        self.create(LEFT, tags=["速度", "左轮"], enum_labels={"0": "IDLE"})
        counts_before = self.counts()
        core_before = self.core_snapshot()
        urls = [
            (DEFAULT_PREFIX, {"build_id": BUILD_A}),
            (DEFAULT_PREFIX, {"var_key": LEFT}),
            (DEFAULT_PREFIX, {"query": "左轮"}),
            (DEFAULT_PREFIX, {"tag": "速度"}),
            (DEFAULT_PREFIX, {"file": "speed_control", "provenance": "manual"}),
            (self.url(LEFT), None),
            (self.url(LEFT, suffix="/revisions"), None),
        ]
        for url, params in urls:
            response = self.client.get(url, params=params)
            self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self.counts(), counts_before)
        self.assertEqual(self.core_snapshot(), core_before)


# ---------------------------------------------------------------------------
# PUT/POST /api/v1/annotations/{build_id}/{var_key} : upsert, validation, 409
# ---------------------------------------------------------------------------

class UpsertHttpTests(AnnotationHttpCase):
    def test_put_create_returns_200_aligned_record_and_get_matches(self):
        before = self.core_snapshot()
        payload = {
            "display_name": "左轮实际速度",
            "description": "左侧编码器测量的实际轮速，车辆前进为正",
            "unit": "m/s",
            "range": {"min": -5, "max": 5},
            "enum_labels": {"0": "IDLE", "1": "RUN"},
            "tags": ["速度", "左轮", "编码器"],
            "provenance": "manual",
            "expected_revision": 0,
            "author": "mallory",  # must be ignored in favour of the actor
        }
        response = self.client.put(self.url(LEFT), json=payload)
        self.assertEqual(response.status_code, 200, response.text)
        record = response.json()
        self.assertEqual(set(record), set(RECORD_KEYS))
        self.assertEqual(record["build_id"], BUILD_A)
        self.assertEqual(record["var_key"], LEFT)
        self.assertEqual(record["display_name"], "左轮实际速度")
        self.assertEqual(record["description"], "左侧编码器测量的实际轮速，车辆前进为正")
        self.assertEqual(record["unit"], "m/s")
        self.assertEqual(record["range"], {"min": -5, "max": 5})
        self.assertEqual(record["enum_labels"], {"0": "IDLE", "1": "RUN"})
        self.assertEqual(record["tags"], ["速度", "左轮", "编码器"])
        self.assertEqual(record["provenance"], "manual")
        self.assertIsNone(record["confidence"])
        self.assertEqual(record["author"], "local")
        self.assertEqual(record["revision"], 1)
        self.assertEqual(record["created_at"], self.clock.value)
        self.assertEqual(record["updated_at"], self.clock.value)

        fetched = self.get_record()
        self.assertEqual(fetched.status_code, 200, fetched.text)
        self.assertEqual(fetched.json(), record)
        self.assertEqual(self.annotations.get(BUILD_A, LEFT), record)
        self.assertEqual(self.core_snapshot(), before)
        self.assertEqual(self.count(REVISION_TABLE), 1)

    def test_post_alias_creates_and_updates_like_put(self):
        created = self.client.post(self.url(LEFT), json={
            "display_name": "POST 新建", "expected_revision": 0,
        })
        self.assertEqual(created.status_code, 200, created.text)
        first = created.json()
        self.assertEqual(first["revision"], 1)
        self.assertEqual(first["author"], "local")
        self.assertEqual(first["display_name"], "POST 新建")

        self.clock.advance(10)
        updated = self.client.post(self.url(LEFT), json={
            "unit": "km/h", "expected_revision": 1,
        })
        self.assertEqual(updated.status_code, 200, updated.text)
        second = updated.json()
        self.assertEqual(second["revision"], 2)
        self.assertEqual(second["display_name"], "POST 新建")
        self.assertEqual(second["unit"], "km/h")
        self.assertEqual(second["created_at"], first["created_at"])
        self.assertEqual(second["updated_at"], self.clock.value)
        self.assertEqual([entry["action"] for entry in self.annotations.revisions(BUILD_A, LEFT)],
                         ["update", "create"])

    def test_put_partial_merge_and_explicit_clears(self):
        first = self.create(LEFT)
        self.assertEqual(first.status_code, 200, first.text)
        original = first.json()

        self.clock.advance(10)
        merged = self.client.put(self.url(LEFT), json={
            "unit": "km/h", "tags": ["新标签"], "expected_revision": 1,
        })
        self.assertEqual(merged.status_code, 200, merged.text)
        after_merge = merged.json()
        self.assertEqual(after_merge["revision"], 2)
        for field in ("display_name", "description", "range", "enum_labels", "provenance", "author"):
            self.assertEqual(after_merge[field], original[field], field)
        self.assertEqual(after_merge["unit"], "km/h")
        self.assertEqual(after_merge["tags"], ["新标签"])
        self.assertEqual(after_merge["updated_at"], self.clock.value)

        self.clock.advance(10)
        cleared = self.client.put(self.url(LEFT), json={
            "display_name": None, "range": None, "enum_labels": {}, "tags": [],
            "expected_revision": 2,
        })
        self.assertEqual(cleared.status_code, 200, cleared.text)
        after_clear = cleared.json()
        self.assertEqual(after_clear["revision"], 3)
        self.assertIsNone(after_clear["display_name"])
        self.assertIsNone(after_clear["range"])
        self.assertEqual(after_clear["enum_labels"], {})
        self.assertEqual(after_clear["tags"], [])
        self.assertEqual(after_clear["description"], original["description"])
        self.assertEqual(after_clear["unit"], "km/h")
        self.assertEqual(self.annotations.annotations_for(BUILD_A, [LEFT]), {LEFT: after_clear})

        # Clearing every field is refused; state stays at revision 3.
        self.clock.advance(10)
        refused = self.client.put(self.url(LEFT), json={
            "description": None, "unit": None, "expected_revision": 3,
        })
        self.assertEqual(refused.status_code, 422, refused.text)
        self.assertIn("标注内容不能全为空", refused.json()["detail"])
        self.assertEqual(self.get_record().json(), after_clear)
        self.assertEqual(len(self.annotations.revisions(BUILD_A, LEFT)), 3)

    def test_put_full_record_round_trip_and_readonly_fields_ignored(self):
        created = self.client.put(self.url(LEFT), json={
            "display_name": "只读字段测试", "tags": ["回传"],
            "created_at": 1, "updated_at": 2, "revision": 99,
            "expected_revision": 0,
        })
        self.assertEqual(created.status_code, 200, created.text)
        first = created.json()
        self.assertEqual(first["revision"], 1)
        self.assertEqual(first["created_at"], self.clock.value)
        self.assertEqual(first["updated_at"], self.clock.value)

        body = dict(first)
        body["expected_revision"] = first["revision"]
        body["display_name"] = "回传编辑"
        self.clock.advance(10)
        response = self.client.put(self.url(LEFT), json=body)
        self.assertEqual(response.status_code, 200, response.text)
        second = response.json()
        self.assertEqual(second["revision"], 2)
        self.assertEqual(second["display_name"], "回传编辑")
        self.assertEqual(second["tags"], ["回传"])
        self.assertEqual(second["created_at"], first["created_at"])
        self.assertEqual(second["updated_at"], self.clock.value)
        self.assertEqual(second["author"], "local")

    def test_put_author_comes_from_authenticated_actor(self):
        response = self.client.put(self.url(LEFT), json={
            "display_name": "alice 的标注", "author": "mallory", "expected_revision": 0,
        }, headers=headers_for("alice"))
        self.assertEqual(response.status_code, 200, response.text)
        record = response.json()
        self.assertEqual(record["author"], "alice")
        self.assertEqual(record["revision"], 1)
        revision = self.annotations.revisions(BUILD_A, LEFT)[0]
        self.assertEqual(revision["actor"], "alice")
        self.assertEqual(revision["snapshot"]["author"], "alice")
        self.assertEqual(self.get_record(role="alice").json()["author"], "alice")

        local = self.client.put(self.url(RIGHT), json={
            "display_name": "本地标注", "author": "mallory", "expected_revision": 0,
        })
        self.assertEqual(local.status_code, 200, local.text)
        self.assertEqual(local.json()["author"], "local")
        self.assertEqual(self.annotations.revisions(BUILD_A, RIGHT)[0]["actor"], "local")

    def test_put_body_build_and_var_must_match_path(self):
        wrong_build = self.client.put(self.url(LEFT), json={
            "display_name": "x", "build_id": BUILD_B, "expected_revision": 0,
        })
        self.assertEqual(wrong_build.status_code, 422, wrong_build.text)
        self.assertIn("build_id 与路径不一致", wrong_build.json()["detail"])
        wrong_key = self.client.put(self.url(LEFT), json={
            "display_name": "x", "var_key": RIGHT, "expected_revision": 0,
        })
        self.assertEqual(wrong_key.status_code, 422, wrong_key.text)
        self.assertIn("var_key 与路径不一致", wrong_key.json()["detail"])
        null_build = self.client.put(self.url(LEFT), json={
            "display_name": "x", "build_id": None, "expected_revision": 0,
        })
        self.assertEqual(null_build.status_code, 422, null_build.text)
        self.assertEqual(self.count(TABLE), 0)

        matching = self.client.put(self.url(LEFT), json={
            "display_name": "x", "build_id": BUILD_A, "var_key": LEFT,
            "expected_revision": 0,
        })
        self.assertEqual(matching.status_code, 200, matching.text)
        self.assertEqual(self.count(TABLE), 1)

    def test_put_unknown_fields_rejected_422(self):
        one = self.client.put(self.url(LEFT), json={
            "display_name": "x", "bogus": 1, "expected_revision": 0,
        })
        self.assertEqual(one.status_code, 422, one.text)
        self.assertEqual(one.json()["detail"], "未知字段：bogus")
        many = self.client.put(self.url(LEFT), json={
            "display_name": "x", "z": 1, "a": 2, "expected_revision": 0,
        })
        self.assertEqual(many.status_code, 422, many.text)
        self.assertEqual(many.json()["detail"], "未知字段：a、z")
        self.assertEqual(self.count(TABLE), 0)
        self.assertEqual(self.get_record().status_code, 404)

    def test_put_empty_patch_rejected_422_without_revision_or_author_change(self):
        # A body with no editable business field is an empty update: author,
        # read-only fields, expected_revision, force, echoed path keys or {}
        # alone are refused before the data layer is called.
        payloads = [
            {},
            {"author": "mallory"},
            {"expected_revision": 0},
            {"expected_revision": 1, "force": True},
            {"force": False},
            {"created_at": 1, "updated_at": 2, "revision": 99},
            {"build_id": BUILD_A, "var_key": LEFT},
            {"author": "mallory", "expected_revision": 0, "force": True,
             "created_at": 1, "updated_at": 2, "revision": 99,
             "build_id": BUILD_A, "var_key": LEFT},
        ]
        for method in ("put", "post"):
            for payload in payloads:
                with self.subTest(method=method, payload=payload):
                    response = getattr(self.client, method)(self.url(LEFT), json=payload)
                    self.assertEqual(response.status_code, 422, response.text)
                    detail = response.json()["detail"]
                    self.assertIn("至少提供一个可编辑字段", detail)
                    for field in ("display_name", "description", "unit", "range",
                                  "enum_labels", "tags", "provenance", "confidence"):
                        self.assertIn(field, detail)
        # No row, no revision, no author was created for a non-existent key.
        self.assertEqual(self.count(TABLE), 0)
        self.assertEqual(self.count(REVISION_TABLE), 0)
        self.assertEqual(self.get_record().status_code, 404)

        # On an existing annotation: an empty patch must not add a revision
        # or change the author, even when the body carries an author value.
        created = self.create(LEFT, role="alice")
        self.assertEqual(created.status_code, 200, created.text)
        original = created.json()
        self.assertEqual(original["author"], "alice")
        self.assertEqual(original["revision"], 1)
        self.clock.advance(10)
        for method in ("put", "post"):
            for payload in (
                {},
                {"author": "mallory"},
                {"author": "mallory", "expected_revision": 1},
                {"expected_revision": 1, "force": True},
                {"created_at": 11, "updated_at": 12, "revision": 7},
                {"build_id": BUILD_A, "var_key": LEFT, "author": "mallory"},
            ):
                with self.subTest(existing=method, payload=payload):
                    response = getattr(self.client, method)(self.url(LEFT), json=payload)
                    self.assertEqual(response.status_code, 422, response.text)
                    self.assertIn("至少提供一个可编辑字段", response.json()["detail"])
        self.assertEqual(self.get_record().json(), original)
        self.assertEqual(self.get_record(role="alice").json(), original)
        revisions = self.annotations.revisions(BUILD_A, LEFT)
        self.assertEqual(len(revisions), 1)
        self.assertEqual([entry["action"] for entry in revisions], ["create"])
        self.assertEqual(revisions[0]["actor"], "alice")
        self.assertEqual(revisions[0]["snapshot"]["author"], "alice")
        self.assertEqual(self.count(REVISION_TABLE), 1)
        self.assertEqual(self.count(TABLE), 1)
        self.assertEqual(original["updated_at"], self.clock.value - 10)

    def test_put_empty_content_rejected_422(self):
        # Business fields ARE present (so this is not the "empty patch" 422),
        # but they end up empty: the data layer's own 422 still applies.
        cases = [
            {"display_name": "   "},
            {"display_name": "   ", "description": None, "tags": [], "enum_labels": {},
             "range": None, "expected_revision": 0},
            {"display_name": None, "provenance": "manual", "confidence": None},
        ]
        for payload in cases:
            with self.subTest(payload=payload):
                response = self.client.put(self.url(LEFT), json=payload)
                self.assertEqual(response.status_code, 422, response.text)
                self.assertIn("标注内容不能全为空", response.json()["detail"])
        self.assertEqual(self.count(TABLE), 0)
        self.assertEqual(self.count(REVISION_TABLE), 0)
        self.assertEqual(self.get_record().status_code, 404)

        # On an existing record, clearing the last content through a present
        # business field is still refused by the data layer and changes nothing.
        self.assertEqual(self.create(LEFT).status_code, 200)
        before = self.get_record().json()
        self.clock.advance(10)
        refused = self.client.put(self.url(LEFT), json={
            "display_name": "   ", "description": None, "unit": None, "range": None,
            "enum_labels": {}, "tags": [], "expected_revision": 1,
        })
        self.assertEqual(refused.status_code, 422, refused.text)
        self.assertIn("标注内容不能全为空", refused.json()["detail"])
        self.assertEqual(self.get_record().json(), before)
        self.assertEqual(len(self.annotations.revisions(BUILD_A, LEFT)), 1)
        self.assertEqual(self.count(REVISION_TABLE), 1)

    def test_put_validation_errors_422(self):
        cases = [
            ({"display_name": "AI", "provenance": "code-ai", "expected_revision": 0}, "confidence"),
            ({"display_name": "AI", "provenance": "code-ai", "confidence": 1.5,
              "expected_revision": 0}, "confidence"),
            ({"display_name": "x", "provenance": "robot", "expected_revision": 0}, "provenance"),
            ({"display_name": "x", "tags": "速度", "expected_revision": 0}, "tags"),
            ({"display_name": "x", "range": {"min": 5, "max": -1},
              "expected_revision": 0}, "range.min"),
            ({"display_name": "x", "enum_labels": {"0": ""},
              "expected_revision": 0}, "enum_labels"),
            ({"display_name": "x", "expected_revision": -1}, "expected_revision"),
            ({"display_name": "x", "expected_revision": "1"}, "expected_revision"),
            ({"display_name": "x", "expected_revision": True}, "expected_revision"),
            ({"display_name": "x", "force": "yes", "expected_revision": 0}, "force"),
            ({"display_name": "x", "force": 1, "expected_revision": 0}, "force"),
            ({"display_name": "a\nb", "expected_revision": 0}, "display_name"),
            ({"display_name": "x" * 257, "expected_revision": 0}, "display_name"),
        ]
        for payload, fragment in cases:
            with self.subTest(fragment=fragment, payload=list(payload)):
                response = self.client.put(self.url(LEFT), json=payload)
                self.assertEqual(response.status_code, 422, response.text)
                self.assertIn(fragment, response.json()["detail"])
        self.assertEqual(self.count(TABLE), 0)
        self.assertEqual(self.count(REVISION_TABLE), 0)

    def test_put_invalid_json_or_non_object_422(self):
        cases = [
            (b"", "请求体必须是非空 JSON 对象"),
            (b"{bad", "请求体不是有效 JSON"),
            (b"[1, 2]", "请求体必须是 JSON 对象"),
            (b'"text"', "请求体必须是 JSON 对象"),
            (b"null", "请求体必须是 JSON 对象"),
        ]
        for raw, fragment in cases:
            with self.subTest(raw=raw):
                response = self.client.put(
                    self.url(LEFT), content=raw, headers={"content-type": "application/json"},
                )
                self.assertEqual(response.status_code, 422, response.text)
                self.assertIn(fragment, response.json()["detail"])
        self.assertEqual(self.count(TABLE), 0)

    def test_put_body_too_large_returns_413(self):
        _app, client = self.make_app(max_body_bytes=512)
        oversized = client.put(self.url(LEFT), json={
            "display_name": "x" * 600, "expected_revision": 0,
        })
        self.assertEqual(oversized.status_code, 413, oversized.text)
        self.assertEqual(oversized.json(), {"detail": "上传超出限制"})
        self.assertEqual(self.count(TABLE), 0)
        # A payload under the configured cap still works.
        fits = client.put(self.url(LEFT), json={"display_name": "ok", "expected_revision": 0})
        self.assertEqual(fits.status_code, 200, fits.text)
        self.assertEqual(self.count(TABLE), 1)

    def test_put_conflict_revision_mismatch_returns_409_with_existing(self):
        first = self.create(LEFT)
        self.assertEqual(first.status_code, 200, first.text)
        self.clock.advance(10)
        updated = self.client.put(self.url(LEFT), json={
            "display_name": "第二版", "expected_revision": 1,
        })
        self.assertEqual(updated.status_code, 200, updated.text)
        second = updated.json()
        self.clock.advance(10)
        before = self.get_record().json()
        self.assertEqual(before, second)

        stale = self.client.put(self.url(LEFT), json={
            "display_name": "旧客户端", "expected_revision": 1,
        })
        self.assertEqual(stale.status_code, 409, stale.text)
        body = stale.json()
        self.assertEqual(set(body), {"detail", "code", "existing"})
        self.assertEqual(body["code"], "revision_mismatch")
        self.assertEqual(body["existing"], second)
        self.assertIn("期望版本 1", body["detail"])
        self.assertIn("当前版本 2", body["detail"])
        self.assertEqual(self.get_record().json(), before)
        self.assertEqual([entry["revision"] for entry in self.annotations.revisions(BUILD_A, LEFT)],
                         [2, 1])

        # expected_revision is optional: without it the write is allowed (the
        # UI is advised to always send the revision it loaded).
        self.clock.advance(10)
        unchecked = self.client.put(self.url(LEFT), json={"unit": "km/h"})
        self.assertEqual(unchecked.status_code, 200, unchecked.text)
        third = unchecked.json()
        self.assertEqual(third["revision"], 3)
        self.assertEqual(third["display_name"], "第二版")
        self.assertEqual(third["unit"], "km/h")

    def test_put_expected_revision_zero_conflicts_when_annotation_exists(self):
        self.create(LEFT)
        response = self.client.put(self.url(LEFT), json={
            "display_name": "重复新建", "expected_revision": 0,
        })
        self.assertEqual(response.status_code, 409, response.text)
        body = response.json()
        self.assertEqual(body["code"], "revision_mismatch")
        self.assertEqual(body["existing"]["revision"], 1)
        self.assertIn("期望新建标注", body["detail"])
        current = self.get_record().json()
        self.assertEqual(current["display_name"], "左轮实际速度")
        self.assertEqual(current["revision"], 1)

    def test_put_force_is_only_honoured_from_explicit_body(self):
        self.create(LEFT)  # manual, revision 1
        ai_body = {
            "display_name": "AI 推断", "provenance": "code-ai",
            "confidence": 0.8, "expected_revision": 1,
        }

        # Query-string force must be ignored, even when explicitly appended.
        query_force = self.client.put(self.url(LEFT) + "?force=true", json=ai_body)
        self.assertEqual(query_force.status_code, 409, query_force.text)
        self.assertEqual(query_force.json()["code"], "provenance_protected")
        self.assertEqual(query_force.json()["existing"]["provenance"], "manual")
        self.assertIn("force", query_force.json()["detail"])

        explicit_false = self.client.put(self.url(LEFT), json={**ai_body, "force": False})
        self.assertEqual(explicit_false.status_code, 409, explicit_false.text)
        self.assertEqual(explicit_false.json()["existing"]["revision"], 1)

        wrong_type = self.client.put(self.url(LEFT), json={**ai_body, "force": "true"})
        self.assertEqual(wrong_type.status_code, 422, wrong_type.text)
        self.assertIn("force 必须是布尔值", wrong_type.json()["detail"])
        self.assertEqual(self.get_record().json()["revision"], 1)

        self.clock.advance(10)
        confirmed = self.client.put(self.url(LEFT), json={**ai_body, "force": True})
        self.assertEqual(confirmed.status_code, 200, confirmed.text)
        record = confirmed.json()
        self.assertEqual(record["revision"], 2)
        self.assertEqual(record["provenance"], "code-ai")
        self.assertEqual(record["confidence"], 0.8)
        self.assertEqual(record["author"], "local")
        revision = self.annotations.revisions(BUILD_A, LEFT)[0]
        self.assertEqual(revision["action"], "update")
        self.assertEqual(revision["actor"], "local")
        self.assertEqual(revision["snapshot"]["provenance"], "code-ai")

    def test_put_provenance_rules_over_http(self):
        manual = self.create(LEFT, display_name="人工标注")
        self.assertEqual(manual.status_code, 200, manual.text)

        ai = {"display_name": "AI 标注", "provenance": "code-ai", "confidence": 0.8,
              "expected_revision": 1}
        blocked = self.client.put(self.url(LEFT), json=ai)
        self.assertEqual(blocked.status_code, 409, blocked.text)
        self.assertEqual(blocked.json()["code"], "provenance_protected")
        self.assertEqual(blocked.json()["existing"], manual.json())
        self.assertEqual(self.get_record().json(), manual.json())

        forced = self.client.put(self.url(LEFT), json={**ai, "force": True})
        self.assertEqual(forced.status_code, 200, forced.text)
        self.assertEqual(forced.json()["provenance"], "code-ai")
        self.assertEqual(forced.json()["revision"], 2)

        # imported may overwrite code-ai without force; the old confidence is
        # cleared because the provenance changed and no new confidence was sent.
        imported = self.client.put(self.url(LEFT), json={
            "display_name": "导入标注", "provenance": "imported", "expected_revision": 2,
        })
        self.assertEqual(imported.status_code, 200, imported.text)
        self.assertEqual(imported.json()["provenance"], "imported")
        self.assertIsNone(imported.json()["confidence"])
        self.assertEqual(imported.json()["revision"], 3)

        # code-ai may not silently overwrite imported either.
        blocked_again = self.client.put(self.url(LEFT), json={
            "display_name": "AI 覆盖导入", "provenance": "code-ai",
            "confidence": 0.7, "expected_revision": 3,
        })
        self.assertEqual(blocked_again.status_code, 409, blocked_again.text)
        self.assertEqual(blocked_again.json()["code"], "provenance_protected")
        self.assertEqual(blocked_again.json()["existing"]["provenance"], "imported")
        self.assertEqual(self.get_record().json()["revision"], 3)

        # manual may overwrite anything; switching away from code-ai clears
        # confidence unless the caller explicitly supplies it.
        human = self.client.put(self.url(LEFT), json={
            "display_name": "人工覆盖 AI", "provenance": "manual", "expected_revision": 3,
        })
        self.assertEqual(human.status_code, 200, human.text)
        self.assertEqual(human.json()["provenance"], "manual")
        self.assertIsNone(human.json()["confidence"])
        self.assertEqual(human.json()["revision"], 4)
        self.assertEqual(human.json()["author"], "local")

    def test_put_invalid_path_keys_422(self):
        urls = [
            f"{DEFAULT_PREFIX}/{'a' * 129}/{LEFT}",
            f"{DEFAULT_PREFIX}/{BUILD_A}/{'b' * 257}",
            f"{DEFAULT_PREFIX}/%20/{LEFT}",
            f"{DEFAULT_PREFIX}/{BUILD_A}/a%20b",
        ]
        for url in urls:
            with self.subTest(url=url[:80]):
                response = self.client.put(url, json={"display_name": "x", "expected_revision": 0})
                self.assertEqual(response.status_code, 422, response.text)
                self.assertIsInstance(response.json()["detail"], str)
        self.assertEqual(self.count(TABLE), 0)


# ---------------------------------------------------------------------------
# DELETE /api/v1/annotations/{build_id}/{var_key}
# ---------------------------------------------------------------------------

class DeleteHttpTests(AnnotationHttpCase):
    def test_delete_with_query_revision_removes_only_annotation_and_is_idempotent(self):
        created = self.create(LEFT)
        self.assertEqual(created.status_code, 200, created.text)
        first = created.json()
        core_before = self.core_snapshot()

        response = self.client.delete(self.url(LEFT), params={"expected_revision": 1})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json(), {
            "deleted": True, "build_id": BUILD_A, "var_key": LEFT,
        })
        self.assertEqual(self.get_record().status_code, 404)
        self.assertEqual(self.count(TABLE), 0)
        self.assertEqual(self.count(TAG_TABLE), 0)
        self.assertEqual(self.count(REVISION_TABLE), 2)  # create + delete
        # Only annotation tables changed; idx/state (and thus the variable) are untouched.
        self.assertEqual(self.core_snapshot(), core_before)
        self.assertEqual({item["build_id"] for item in self.store.list_indexes()},
                         {BUILD_A, BUILD_B})
        revisions = self.annotations.revisions(BUILD_A, LEFT)
        self.assertEqual([(entry["revision"], entry["action"]) for entry in revisions],
                         [(2, "delete"), (1, "create")])
        self.assertEqual(revisions[0]["snapshot"], first)

        # Idempotent repeat: no new revision, still 200 with deleted=false.
        again = self.client.delete(self.url(LEFT), params={"expected_revision": 0})
        self.assertEqual(again.status_code, 200, again.text)
        self.assertEqual(again.json(), {
            "deleted": False, "build_id": BUILD_A, "var_key": LEFT,
        })
        self.assertEqual(self.count(REVISION_TABLE), 2)
        # The variable index entry is still present and searchable via the index list.
        self.assertEqual(len(self.store.list_indexes()), 2)

    def test_delete_with_body_revision_ignores_body_author(self):
        self.assertEqual(self.create(LEFT, role="alice").status_code, 200)
        response = self.client.request(
            "DELETE", self.url(LEFT),
            json={"expected_revision": 1, "author": "mallory"},
            headers=headers_for("alice"),
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertTrue(response.json()["deleted"])
        revision = self.annotations.revisions(BUILD_A, LEFT)[0]
        self.assertEqual(revision["action"], "delete")
        self.assertEqual(revision["actor"], "alice")
        self.assertEqual(revision["snapshot"]["author"], "alice")
        self.assertEqual(self.count(TABLE), 0)

    def test_delete_without_expected_revision_removes_current_annotation(self):
        self.create(LEFT)
        self.create(RIGHT, display_name="右轮实际速度")
        left = self.client.delete(self.url(LEFT))
        self.assertEqual(left.status_code, 200, left.text)
        self.assertEqual(left.json(), {"deleted": True, "build_id": BUILD_A, "var_key": LEFT})
        # A body containing only an (ignored) author is accepted and treated as no lock.
        right = self.client.request("DELETE", self.url(RIGHT), json={"author": "mallory"})
        self.assertEqual(right.status_code, 200, right.text)
        self.assertTrue(right.json()["deleted"])
        self.assertEqual(self.count(TABLE), 0)
        self.assertEqual(self.get_record(LEFT).status_code, 404)
        self.assertEqual(self.get_record(RIGHT).status_code, 404)
        self.assertEqual(self.count(REVISION_TABLE), 4)  # create + delete for each

    def test_delete_stale_revision_returns_409_with_current_existing(self):
        self.create(LEFT)
        self.clock.advance(10)
        updated = self.client.put(self.url(LEFT), json={
            "display_name": "第二版", "expected_revision": 1,
        })
        self.assertEqual(updated.status_code, 200, updated.text)
        current = updated.json()
        self.assertEqual(current["revision"], 2)

        stale = self.client.delete(self.url(LEFT), params={"expected_revision": 1})
        self.assertEqual(stale.status_code, 409, stale.text)
        body = stale.json()
        self.assertEqual(set(body), {"detail", "code", "existing"})
        self.assertEqual(body["code"], "revision_mismatch")
        self.assertEqual(body["existing"], current)
        self.assertIn("期望版本 1", body["detail"])
        self.assertIn("当前版本 2", body["detail"])
        self.assertEqual(self.get_record().json(), current)
        self.assertEqual(self.count(TABLE), 1)

        zero = self.client.delete(self.url(LEFT), params={"expected_revision": 0})
        self.assertEqual(zero.status_code, 409, zero.text)
        self.assertEqual(zero.json()["existing"], current)
        self.assertEqual(self.count(TABLE), 1)

        ok = self.client.delete(self.url(LEFT), params={"expected_revision": 2})
        self.assertEqual(ok.status_code, 200, ok.text)
        self.assertTrue(ok.json()["deleted"])
        self.assertEqual(self.get_record().status_code, 404)

    def test_delete_query_and_body_expected_revision_must_agree(self):
        self.create(LEFT)
        conflict = self.client.request(
            "DELETE", self.url(LEFT),
            params={"expected_revision": 1}, json={"expected_revision": 2},
        )
        self.assertEqual(conflict.status_code, 422, conflict.text)
        self.assertIn("expected_revision", conflict.json()["detail"])
        self.assertIn("不一致", conflict.json()["detail"])
        self.assertEqual(self.get_record().status_code, 200)
        self.assertEqual(self.count(REVISION_TABLE), 1)

        agreed = self.client.request(
            "DELETE", self.url(LEFT),
            params={"expected_revision": 1}, json={"expected_revision": 1},
        )
        self.assertEqual(agreed.status_code, 200, agreed.text)
        self.assertTrue(agreed.json()["deleted"])
        self.assertEqual(self.get_record().status_code, 404)

    def test_delete_rejects_unknown_fields_and_invalid_body_422(self):
        self.create(LEFT)
        cases = [
            ({"bogus": 1}, "未知字段：bogus"),
            ({"expected_revision": -1}, "expected_revision"),
            ({"expected_revision": "1"}, "expected_revision"),
            ({"expected_revision": True}, "expected_revision"),
            ({"expected_revision": None, "author": "mallory"}, None),  # null == no lock
        ]
        for payload, fragment in cases:
            with self.subTest(payload=payload):
                response = self.client.request("DELETE", self.url(LEFT), json=payload)
                if fragment is None:
                    # null means "no lock"; this one succeeds and removes the row.
                    self.assertEqual(response.status_code, 200, response.text)
                    self.assertTrue(response.json()["deleted"])
                    self.assertEqual(self.count(TABLE), 0)
                    # Recreate for the remaining checks.
                    self.assertEqual(self.create(LEFT).status_code, 200)
                    continue
                self.assertEqual(response.status_code, 422, response.text)
                self.assertIn(fragment, response.json()["detail"])
                self.assertEqual(self.get_record().status_code, 200)

        invalid_json = self.client.request(
            "DELETE", self.url(LEFT), content=b"{oops",
            headers={"content-type": "application/json"},
        )
        self.assertEqual(invalid_json.status_code, 422, invalid_json.text)
        self.assertIn("不是有效 JSON", invalid_json.json()["detail"])
        non_object = self.client.request("DELETE", self.url(LEFT), json=[1, 2])
        self.assertEqual(non_object.status_code, 422, non_object.text)
        self.assertIn("必须是 JSON 对象", non_object.json()["detail"])
        self.assertEqual(self.get_record().status_code, 200)
        self.assertEqual(self.count(TABLE), 1)

    def test_delete_missing_annotation_is_not_an_error(self):
        absent = self.client.delete(self.url(ORPHAN))
        self.assertEqual(absent.status_code, 200, absent.text)
        self.assertEqual(absent.json(), {
            "deleted": False, "build_id": BUILD_A, "var_key": ORPHAN,
        })
        absent_zero = self.client.delete(self.url(ORPHAN), params={"expected_revision": 0})
        self.assertEqual(absent_zero.status_code, 200, absent_zero.text)
        self.assertFalse(absent_zero.json()["deleted"])

        stale = self.client.delete(self.url(ORPHAN), params={"expected_revision": 1})
        self.assertEqual(stale.status_code, 409, stale.text)
        body = stale.json()
        self.assertEqual(set(body), {"detail", "code", "existing"})
        self.assertEqual(body["code"], "revision_mismatch")
        self.assertIsNone(body["existing"])
        self.assertIn("期望版本 1", body["detail"])
        self.assertIn("当前版本 0", body["detail"])
        self.assertEqual(self.count(TABLE), 0)
        self.assertEqual(self.count(REVISION_TABLE), 0)


# ---------------------------------------------------------------------------
# revisions / restore
# ---------------------------------------------------------------------------

class RevisionRestoreHttpTests(AnnotationHttpCase):
    def test_revisions_envelope_newest_first_with_snapshots_and_actors(self):
        first = self.create(LEFT)
        self.assertEqual(first.status_code, 200, first.text)
        first_record = first.json()
        self.clock.advance(10)
        second = self.client.put(self.url(LEFT), json={
            "display_name": "第二版", "unit": "km/h", "expected_revision": 1,
        }, headers=headers_for("alice"))
        self.assertEqual(second.status_code, 200, second.text)
        second_record = second.json()

        response = self.client.get(self.url(LEFT, suffix="/revisions"))
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(set(body), {"items"})
        items = body["items"]
        self.assertEqual([entry["revision"] for entry in items], [2, 1])
        self.assertEqual([entry["action"] for entry in items], ["update", "create"])
        self.assertEqual([entry["actor"] for entry in items], ["alice", "local"])
        for entry in items:
            self.assertEqual(set(entry), {
                "revision", "action", "snapshot", "actor", "recorded_at",
            })
        self.assertEqual(items[0]["snapshot"], second_record)
        self.assertEqual(items[1]["snapshot"], first_record)
        self.assertEqual(items[0]["recorded_at"], second_record["updated_at"])
        self.assertEqual(items[1]["recorded_at"], first_record["updated_at"])
        self.assertEqual(items[0]["snapshot"]["author"], "alice")

        unknown = self.client.get(self.url(ORPHAN, suffix="/revisions"))
        self.assertEqual(unknown.status_code, 200, unknown.text)
        self.assertEqual(unknown.json(), {"items": []})

    def test_revisions_survive_delete_and_recreate(self):
        first = self.create(LEFT)
        self.assertEqual(first.status_code, 200, first.text)
        self.clock.advance(5)
        second = self.client.put(self.url(LEFT), json={
            "display_name": "第二版", "expected_revision": 1,
        })
        self.assertEqual(second.status_code, 200, second.text)
        second_record = second.json()

        self.clock.advance(5)
        deleted = self.client.delete(self.url(LEFT), params={"expected_revision": 2},
                                     headers=headers_for("alice"))
        self.assertEqual(deleted.status_code, 200, deleted.text)
        self.assertEqual(self.get_record().status_code, 404)
        # The annotation is gone but its append-only log is still readable.
        history = self.client.get(self.url(LEFT, suffix="/revisions"))
        self.assertEqual(history.status_code, 200, history.text)
        items = history.json()["items"]
        self.assertEqual([entry["revision"] for entry in items], [3, 2, 1])
        self.assertEqual([entry["action"] for entry in items], ["delete", "update", "create"])
        self.assertEqual(items[0]["snapshot"], second_record)
        self.assertEqual(items[0]["actor"], "alice")
        self.assertEqual(items[0]["snapshot"]["revision"], 2)

        self.clock.advance(5)
        recreated = self.client.post(self.url(LEFT), json={
            "display_name": "重建", "expected_revision": 0,
        })
        self.assertEqual(recreated.status_code, 200, recreated.text)
        record = recreated.json()
        self.assertEqual(record["revision"], 4)
        self.assertEqual(record["display_name"], "重建")
        self.assertEqual(record["author"], "local")
        self.assertEqual(self.get_record().json(), record)
        items = self.client.get(self.url(LEFT, suffix="/revisions")).json()["items"]
        self.assertEqual([entry["revision"] for entry in items], [4, 3, 2, 1])
        self.assertEqual([entry["action"] for entry in items],
                         ["create", "delete", "update", "create"])
        self.assertEqual(items[0]["snapshot"], record)

    def test_restore_rolls_back_content_and_returns_new_revision(self):
        first = self.create(LEFT)
        self.assertEqual(first.status_code, 200, first.text)
        first_record = first.json()
        self.clock.advance(10)
        second = self.client.put(self.url(LEFT), json={
            "display_name": "新名称", "unit": "km/h", "tags": ["新"], "expected_revision": 1,
        })
        self.assertEqual(second.status_code, 200, second.text)
        self.clock.advance(10)
        response = self.client.post(self.url(LEFT, suffix="/restore"), json={
            "revision": 1, "expected_revision": 2, "author": "mallory",
        }, headers=headers_for("alice"))
        self.assertEqual(response.status_code, 200, response.text)
        restored = response.json()
        self.assertEqual(restored["revision"], 3)
        self.assertEqual(restored["author"], "alice")
        for field in ("display_name", "description", "unit", "range", "enum_labels",
                      "tags", "provenance", "confidence"):
            self.assertEqual(restored[field], first_record[field], field)
        self.assertEqual(restored["created_at"], first_record["created_at"])
        self.assertEqual(restored["updated_at"], self.clock.value)
        self.assertEqual(self.get_record().json(), restored)

        revisions = self.annotations.revisions(BUILD_A, LEFT)
        self.assertEqual([entry["revision"] for entry in revisions], [3, 2, 1])
        self.assertEqual([entry["action"] for entry in revisions],
                         ["restore", "update", "create"])
        self.assertEqual(revisions[0]["actor"], "alice")
        self.assertEqual(revisions[0]["snapshot"], restored)
        self.assertEqual(revisions[0]["recorded_at"], restored["updated_at"])

        # Restoring forward to the newer snapshot also appends a new revision.
        self.clock.advance(10)
        forward = self.client.post(self.url(LEFT, suffix="/restore"), json={
            "revision": 2, "expected_revision": 3,
        })
        self.assertEqual(forward.status_code, 200, forward.text)
        later = forward.json()
        self.assertEqual(later["revision"], 4)
        self.assertEqual(later["display_name"], "新名称")
        self.assertEqual(later["unit"], "km/h")
        self.assertEqual(later["tags"], ["新"])
        self.assertEqual(later["author"], "local")
        self.assertEqual(self.get_record().json(), later)

    def test_restore_requires_explicit_force_for_protected_provenance(self):
        ai = self.client.put(self.url(LEFT), json={
            "display_name": "AI 名称", "tags": ["AI"], "provenance": "code-ai",
            "confidence": 0.8, "expected_revision": 0,
        })
        self.assertEqual(ai.status_code, 200, ai.text)
        self.assertEqual(ai.json()["provenance"], "code-ai")
        manual = self.client.put(self.url(LEFT), json={
            "display_name": "人工名称", "provenance": "manual", "expected_revision": 1,
        })
        self.assertEqual(manual.status_code, 200, manual.text)
        manual_record = manual.json()
        self.assertEqual(manual_record["provenance"], "manual")
        self.assertIsNone(manual_record["confidence"])

        protected = self.client.post(self.url(LEFT, suffix="/restore"), json={
            "revision": 1, "expected_revision": 2,
        })
        self.assertEqual(protected.status_code, 409, protected.text)
        body = protected.json()
        self.assertEqual(set(body), {"detail", "code", "existing"})
        self.assertEqual(body["code"], "provenance_protected")
        self.assertEqual(body["existing"], manual_record)
        self.assertIn("force", body["detail"])
        self.assertEqual(self.get_record().json(), manual_record)
        self.assertEqual(len(self.annotations.revisions(BUILD_A, LEFT)), 2)

        # Query-string force is ignored; only the JSON body field can confirm.
        query_force = self.client.post(
            self.url(LEFT, suffix="/restore") + "?force=true",
            json={"revision": 1, "expected_revision": 2},
        )
        self.assertEqual(query_force.status_code, 409, query_force.text)
        self.assertEqual(query_force.json()["code"], "provenance_protected")

        wrong_type = self.client.post(self.url(LEFT, suffix="/restore"), json={
            "revision": 1, "expected_revision": 2, "force": "true",
        })
        self.assertEqual(wrong_type.status_code, 422, wrong_type.text)
        self.assertIn("force 必须是布尔值", wrong_type.json()["detail"])
        self.assertEqual(self.get_record().json(), manual_record)

        self.clock.advance(10)
        confirmed = self.client.post(self.url(LEFT, suffix="/restore"), json={
            "revision": 1, "expected_revision": 2, "force": True, "author": "mallory",
        }, headers=headers_for("alice"))
        self.assertEqual(confirmed.status_code, 200, confirmed.text)
        restored = confirmed.json()
        self.assertEqual(restored["revision"], 3)
        self.assertEqual(restored["provenance"], "code-ai")
        self.assertEqual(restored["confidence"], 0.8)
        self.assertEqual(restored["display_name"], "AI 名称")
        self.assertEqual(restored["tags"], ["AI"])
        self.assertEqual(restored["author"], "alice")
        self.assertEqual(self.get_record().json(), restored)
        revision = self.annotations.revisions(BUILD_A, LEFT)[0]
        self.assertEqual(revision["action"], "restore")
        self.assertEqual(revision["actor"], "alice")

    def test_restore_after_delete_recreates_with_monotonic_revision(self):
        self.create(LEFT)
        self.clock.advance(5)
        updated = self.client.put(self.url(LEFT), json={
            "display_name": "新名称", "unit": "km/h", "expected_revision": 1,
        })
        self.assertEqual(updated.status_code, 200, updated.text)
        self.clock.advance(5)
        deleted = self.client.delete(self.url(LEFT), params={"expected_revision": 2})
        self.assertEqual(deleted.status_code, 200, deleted.text)
        self.assertEqual(self.get_record().status_code, 404)
        self.assertEqual([entry["revision"] for entry in self.annotations.revisions(BUILD_A, LEFT)],
                         [3, 2, 1])

        self.clock.advance(5)
        restored = self.client.post(self.url(LEFT, suffix="/restore"), json={
            "revision": 1, "expected_revision": 0, "author": "mallory",
        }, headers=headers_for("alice"))
        self.assertEqual(restored.status_code, 200, restored.text)
        record = restored.json()
        self.assertEqual(record["revision"], 4)
        self.assertEqual(record["display_name"], "左轮实际速度")
        self.assertEqual(record["unit"], "m/s")
        self.assertEqual(record["author"], "alice")
        self.assertEqual(record["created_at"], self.clock.value)
        self.assertEqual(self.get_record().json(), record)
        revisions = self.annotations.revisions(BUILD_A, LEFT)
        self.assertEqual([entry["revision"] for entry in revisions], [4, 3, 2, 1])
        self.assertEqual([entry["action"] for entry in revisions],
                         ["restore", "delete", "update", "create"])
        self.assertEqual(revisions[0]["actor"], "alice")
        self.assertEqual(revisions[0]["snapshot"], record)

        stale = self.client.post(self.url(LEFT, suffix="/restore"), json={
            "revision": 1, "expected_revision": 0,
        })
        self.assertEqual(stale.status_code, 409, stale.text)
        self.assertEqual(stale.json()["code"], "revision_mismatch")
        self.assertEqual(stale.json()["existing"], record)
        self.assertEqual(self.get_record().json(), record)

    def test_restore_tombstone_target_returns_422(self):
        self.create(LEFT)
        self.clock.advance(5)
        deleted = self.client.delete(self.url(LEFT), params={"expected_revision": 1})
        self.assertEqual(deleted.status_code, 200, deleted.text)
        response = self.client.post(self.url(LEFT, suffix="/restore"), json={
            "revision": 2, "expected_revision": 0,
        })
        self.assertEqual(response.status_code, 422, response.text)
        self.assertIn("不能恢复到删除版本", response.json()["detail"])
        self.assertEqual(self.get_record().status_code, 404)
        self.assertEqual([entry["revision"] for entry in self.annotations.revisions(BUILD_A, LEFT)],
                         [2, 1])

    def test_restore_unknown_revision_returns_404(self):
        never = self.client.post(self.url(ORPHAN, suffix="/restore"), json={"revision": 1})
        self.assertEqual(never.status_code, 404, never.text)
        self.assertEqual(never.json(), {"detail": "找不到修订版本：1"})
        self.assertEqual(self.count(TABLE), 0)
        self.assertEqual(self.count(REVISION_TABLE), 0)

        self.create(LEFT)
        missing = self.client.post(self.url(LEFT, suffix="/restore"), json={
            "revision": 99, "expected_revision": 1,
        })
        self.assertEqual(missing.status_code, 404, missing.text)
        self.assertEqual(missing.json(), {"detail": "找不到修订版本：99"})
        self.assertEqual(self.get_record().status_code, 200)
        self.assertEqual(len(self.annotations.revisions(BUILD_A, LEFT)), 1)

    def test_restore_validation_errors_422(self):
        self.create(LEFT)
        cases = [
            ({}, "缺少 revision"),
            ({"expected_revision": 1}, "缺少 revision"),
            ({"revision": 0}, "revision 必须是正整数"),
            ({"revision": "1"}, "revision 必须是正整数"),
            ({"revision": True}, "revision 必须是正整数"),
            ({"revision": 1, "force": "true"}, "force 必须是布尔值"),
            ({"revision": 1, "force": 1}, "force 必须是布尔值"),
            ({"revision": 1, "expected_revision": -1}, "expected_revision"),
            ({"revision": 1, "expected_revision": "1"}, "expected_revision"),
            ({"revision": 1, "bogus": 1}, "未知字段：bogus"),
        ]
        for payload, fragment in cases:
            with self.subTest(payload=payload):
                response = self.client.post(self.url(LEFT, suffix="/restore"), json=payload)
                self.assertEqual(response.status_code, 422, response.text)
                self.assertIn(fragment, response.json()["detail"])

        url = self.url(LEFT, suffix="/restore")
        empty = self.client.post(url, content=b"", headers={"content-type": "application/json"})
        self.assertEqual(empty.status_code, 422, empty.text)
        self.assertIn("请求体必须是非空 JSON 对象", empty.json()["detail"])
        broken = self.client.post(url, content=b"{oops",
                                  headers={"content-type": "application/json"})
        self.assertEqual(broken.status_code, 422, broken.text)
        self.assertIn("请求体不是有效 JSON", broken.json()["detail"])
        non_object = self.client.post(url, json=[1])
        self.assertEqual(non_object.status_code, 422, non_object.text)
        self.assertIn("请求体必须是 JSON 对象", non_object.json()["detail"])
        self.assertEqual(self.get_record().json()["revision"], 1)
        self.assertEqual(len(self.annotations.revisions(BUILD_A, LEFT)), 1)

    def test_restore_stale_expected_revision_returns_409(self):
        self.create(LEFT)
        self.clock.advance(5)
        update2 = self.client.put(self.url(LEFT), json={
            "display_name": "第二版", "expected_revision": 1,
        })
        self.assertEqual(update2.status_code, 200, update2.text)
        self.clock.advance(5)
        update3 = self.client.put(self.url(LEFT), json={
            "display_name": "第三版", "expected_revision": 2,
        })
        self.assertEqual(update3.status_code, 200, update3.text)
        current = update3.json()

        stale = self.client.post(self.url(LEFT, suffix="/restore"), json={
            "revision": 1, "expected_revision": 2,
        })
        self.assertEqual(stale.status_code, 409, stale.text)
        body = stale.json()
        self.assertEqual(set(body), {"detail", "code", "existing"})
        self.assertEqual(body["code"], "revision_mismatch")
        self.assertEqual(body["existing"], current)
        self.assertIn("期望版本 2", body["detail"])
        self.assertIn("当前版本 3", body["detail"])
        self.assertEqual(self.get_record().json(), current)
        self.assertEqual([entry["revision"] for entry in self.annotations.revisions(BUILD_A, LEFT)],
                         [3, 2, 1])

        ok = self.client.post(self.url(LEFT, suffix="/restore"), json={
            "revision": 1, "expected_revision": 3,
        })
        self.assertEqual(ok.status_code, 200, ok.text)
        self.assertEqual(ok.json()["revision"], 4)
        self.assertEqual(ok.json()["display_name"], "左轮实际速度")


# ---------------------------------------------------------------------------
# POST /api/v1/annotations/suggestions (+ /suggest alias): candidates only
# ---------------------------------------------------------------------------

class SuggestHttpTests(AnnotationHttpCase):
    def test_suggest_returns_candidates_without_writing_any_table(self):
        counts_before = self.counts()
        core_before = self.core_snapshot()
        response = self.client.post(DEFAULT_PREFIX + "/suggestions", json={
            "var": SUGGEST_VAR, "source_text": SUGGEST_SOURCE,
        })
        self.assertEqual(response.status_code, 200, response.text)
        envelope = response.json()
        self.assertEqual(set(envelope), {
            "build_id", "var_key", "var", "generator", "provenance",
            "persisted", "requires_confirmation", "candidates", "warnings",
        })
        self.assertEqual(envelope["build_id"], BUILD_A)
        self.assertEqual(envelope["var_key"], LEFT)
        self.assertEqual(envelope["generator"], "heuristic-v1")
        self.assertEqual(envelope["provenance"], "code-ai")
        self.assertIs(envelope["persisted"], False)
        self.assertIs(envelope["requires_confirmation"], True)
        self.assertEqual(set(envelope["var"]), {
            "key", "name", "file", "type_name", "scope", "unit", "line",
        })
        self.assertEqual(envelope["var"]["name"], "speed_left")
        self.assertEqual(envelope["var"]["file"], "control/speed_control.c")
        self.assertEqual(envelope["var"]["line"], 3)

        # The HTTP body is exactly the pure data-layer envelope for this input.
        self.assertEqual(envelope, suggest_from_source(SUGGEST_VAR, SUGGEST_SOURCE))
        self.assertEqual(len(envelope["candidates"]), 1)
        candidate = envelope["candidates"][0]
        self.assertEqual(set(candidate), {
            "fields", "confidence", "field_confidence", "evidence", "notes",
        })
        self.assertEqual(candidate["fields"]["unit"], "m/s")
        self.assertEqual(candidate["fields"]["range"], {"min": -5, "max": 5})
        self.assertEqual(candidate["fields"]["tags"], ["speed", "left"])
        self.assertGreaterEqual(candidate["confidence"], 0)
        self.assertLessEqual(candidate["confidence"], 1)
        self.assertTrue(set(candidate["field_confidence"]) <= set(candidate["fields"]))
        self.assertTrue(candidate["evidence"])
        self.assertTrue(any("未写入数据库" in warning for warning in envelope["warnings"]))
        self.assertTrue(any("人工确认" in warning for warning in envelope["warnings"]))

        # Nothing was persisted: no DB rows, no revision, no index/state change.
        self.assertEqual(self.counts(), counts_before)
        self.assertEqual(self.core_snapshot(), core_before)
        self.assertEqual(self.count(TABLE), 0)
        self.assertEqual(self.count(REVISION_TABLE), 0)
        self.assertIsNone(self.annotations.get(BUILD_A, LEFT))
        self.assertEqual(self.get_record().status_code, 404)

    def test_suggest_alias_returns_same_envelope(self):
        body = {"var": SUGGEST_VAR, "source_text": SUGGEST_SOURCE}
        alias = self.client.post(DEFAULT_PREFIX + "/suggest", json=body)
        canonical = self.client.post(DEFAULT_PREFIX + "/suggestions", json=body)
        self.assertEqual(alias.status_code, 200, alias.text)
        self.assertEqual(canonical.status_code, 200, canonical.text)
        self.assertEqual(alias.json(), canonical.json())
        self.assertIs(alias.json()["persisted"], False)
        self.assertEqual(self.count(TABLE), 0)

    def test_suggest_without_evidence_returns_no_candidates(self):
        var = {"key": "e" * 32, "name": "a", "type_name": "float"}
        for source in ("", "int unrelated = 1;\n"):
            with self.subTest(source=source):
                response = self.client.post(DEFAULT_PREFIX + "/suggestions", json={
                    "var": var, "source_text": source,
                })
                self.assertEqual(response.status_code, 200, response.text)
                envelope = response.json()
                self.assertEqual(envelope["candidates"], [])
                self.assertIs(envelope["persisted"], False)
                self.assertIs(envelope["requires_confirmation"], True)
                self.assertTrue(any("没有足够" in warning for warning in envelope["warnings"]))
        self.assertEqual(self.count(TABLE), 0)

    def test_suggest_source_text_size_limits(self):
        var = {"key": "e" * 32, "name": "a", "type_name": "float"}
        # Character limit (data layer): > 500,000 chars -> 422, not persisted.
        oversized = self.client.post(DEFAULT_PREFIX + "/suggestions", json={
            "var": var, "source_text": "x" * (MAX_SOURCE_TEXT + 1),
        })
        self.assertEqual(oversized.status_code, 422, oversized.text[:300])
        self.assertIn("source_text 超过 500000 字符限制", oversized.json()["detail"])
        self.assertEqual(self.count(TABLE), 0)

        # Byte limit: a smaller configured cap exercises the default bounded
        # reader and proves the body is rejected before JSON parsing/scanning.
        _app, client = self.make_app(max_suggest_body_bytes=1024)
        too_big = client.post(DEFAULT_PREFIX + "/suggestions", json={
            "var": var, "source_text": "x" * 2000,
        })
        self.assertEqual(too_big.status_code, 413, too_big.text)
        self.assertEqual(too_big.json(), {"detail": "上传超出限制"})
        fits = client.post(DEFAULT_PREFIX + "/suggestions", json={"var": var, "source_text": ""})
        self.assertEqual(fits.status_code, 200, fits.text)
        self.assertIs(fits.json()["persisted"], False)

    def test_suggest_validation_errors_422(self):
        url = DEFAULT_PREFIX + "/suggestions"
        cases = [
            ({}, "缺少 var"),
            ({"var": {"name": "a"}}, "缺少 source_text"),
            ({"var": [], "source_text": ""}, "var 必须是变量元数据映射"),
            ({"var": {"name": "a"}, "source_text": 5}, "source_text 必须是字符串"),
            ({"var": {}, "source_text": ""}, "var 至少需要 name 或 key"),
            ({"var": {"name": "a"}, "source_text": "", "provider": "evil"},
             "未知字段：provider"),
            ({"var": {"name": "a"}, "source_text": "", "build_id": BUILD_A},
             "未知字段：build_id"),
            ({"var": {"name": "a" * 1025}, "source_text": ""},
             "var.name 超过 1024 字符限制"),
            ({"var": {"key": LEFT, "name": "speed_left", "password": "top-secret"},
              "source_text": "", "bogus": 1}, "未知字段：bogus"),
        ]
        for payload, fragment in cases:
            with self.subTest(payload=str(payload)[:100]):
                response = self.client.post(url, json=payload)
                self.assertEqual(response.status_code, 422, response.text)
                self.assertIn(fragment, response.json()["detail"])

        empty = self.client.post(url, content=b"", headers={"content-type": "application/json"})
        self.assertEqual(empty.status_code, 422, empty.text)
        self.assertIn("请求体必须是非空 JSON 对象", empty.json()["detail"])
        broken = self.client.post(url, content=b"{oops",
                                  headers={"content-type": "application/json"})
        self.assertEqual(broken.status_code, 422, broken.text)
        self.assertIn("请求体不是有效 JSON", broken.json()["detail"])
        non_object = self.client.post(url, json=[{"var": {"name": "a"}, "source_text": ""}])
        self.assertEqual(non_object.status_code, 422, non_object.text)
        self.assertIn("请求体必须是 JSON 对象", non_object.json()["detail"])
        # Control: a minimal valid request still succeeds.
        ok = self.client.post(url, json={"var": {"name": "a"}, "source_text": ""})
        self.assertEqual(ok.status_code, 200, ok.text)
        self.assertEqual(self.count(TABLE), 0)

    def test_suggest_only_exposes_normalized_var_fields(self):
        var = {
            "key": LEFT, "name": "speed_left", "type_name": "float",
            "build_id": BUILD_A, "password": "top-secret",
            "path": "C:\\Windows\\win.ini", "author": "mallory",
        }
        response = self.client.post(DEFAULT_PREFIX + "/suggestions", json={
            "var": var, "source_text": "",
        })
        self.assertEqual(response.status_code, 200, response.text)
        envelope = response.json()
        self.assertEqual(set(envelope["var"]), {
            "key", "name", "file", "type_name", "scope", "unit", "line",
        })
        self.assertEqual(envelope["var"]["key"], LEFT)
        self.assertNotIn("top-secret", response.text)
        self.assertNotIn("win.ini", response.text)
        self.assertNotIn("password", response.text)
        self.assertNotIn("author", envelope["var"])
        self.assertEqual(self.count(TABLE), 0)

    def test_suggest_does_not_require_or_touch_annotations_instance(self):
        app, client = self.make_app(annotations=None)
        # No data layer configured yet: DB routes fail loudly, suggest still works.
        missing = client.get(DEFAULT_PREFIX)
        self.assertEqual(missing.status_code, 500, missing.text)
        self.assertEqual(missing.json(), {"detail": "标注服务未初始化"})
        missing_write = client.put(self.url(LEFT), json={
            "display_name": "x", "expected_revision": 0,
        })
        self.assertEqual(missing_write.status_code, 500, missing_write.text)
        generated = client.post(DEFAULT_PREFIX + "/suggestions", json={
            "var": SUGGEST_VAR, "source_text": SUGGEST_SOURCE,
        })
        self.assertEqual(generated.status_code, 200, generated.text)
        self.assertIs(generated.json()["persisted"], False)
        self.assertEqual(self.count(TABLE), 0)

        # Lazy state resolution lets include_router happen before the lifespan.
        app.state.annotations = self.annotations
        listed = client.get(DEFAULT_PREFIX)
        self.assertEqual(listed.status_code, 200, listed.text)
        self.assertEqual(listed.json()["total"], 0)
        created = client.put(self.url(LEFT), json={
            "display_name": "显式保存", "expected_revision": 0,
        })
        self.assertEqual(created.status_code, 200, created.text)
        again = client.post(DEFAULT_PREFIX + "/suggestions", json={
            "var": SUGGEST_VAR, "source_text": SUGGEST_SOURCE,
        })
        self.assertEqual(again.status_code, 200, again.text)
        current = self.annotations.get(BUILD_A, LEFT)
        self.assertEqual(current["display_name"], "显式保存")
        self.assertEqual(current["revision"], 1)
        self.assertEqual(self.count(REVISION_TABLE), 1)

    def test_suggest_requires_edit_and_is_not_auto_adopted(self):
        url = DEFAULT_PREFIX + "/suggestions"
        body = {"var": SUGGEST_VAR, "source_text": SUGGEST_SOURCE}
        denied = self.client.post(url, json=body, headers=headers_for("anonymous"))
        self.assertEqual(denied.status_code, 403, denied.text)
        self.assertEqual(denied.json(), {"detail": "当前连接只允许查看"})
        self.assertEqual(self.count(TABLE), 0)

        generated = self.client.post(url, json=body, headers=headers_for("alice"))
        self.assertEqual(generated.status_code, 200, generated.text)
        envelope = generated.json()
        self.assertIs(envelope["persisted"], False)
        self.assertEqual(self.count(TABLE), 0)
        self.assertEqual(self.count(REVISION_TABLE), 0)
        self.assertEqual(self.get_record().status_code, 404)

        # A human-confirmed adoption is an explicit upsert; candidate fields,
        # provenance and confidence are copied by the caller, not by the server.
        candidate = envelope["candidates"][0]
        adoption = dict(candidate["fields"])
        adoption.update({
            "provenance": "code-ai", "confidence": candidate["confidence"],
            "expected_revision": 0,
        })
        stored = self.client.put(self.url(LEFT), json=adoption, headers=headers_for("alice"))
        self.assertEqual(stored.status_code, 200, stored.text)
        record = stored.json()
        self.assertEqual(record["revision"], 1)
        self.assertEqual(record["provenance"], "code-ai")
        self.assertEqual(record["confidence"], candidate["confidence"])
        self.assertEqual(record["author"], "alice")
        for field, value in candidate["fields"].items():
            self.assertEqual(record[field], value, field)
        self.assertEqual(self.count(TABLE), 1)
        self.assertEqual(self.count(REVISION_TABLE), 1)
        self.assertEqual(self.annotations.revisions(BUILD_A, LEFT)[0]["action"], "create")
        self.assertEqual(self.get_record().json(), record)

    def test_suggest_source_text_with_sql_or_path_payload_is_inert(self):
        before = self.counts()
        evil_source = (
            "'); DROP TABLE variable_annotations; --\n"
            "// 左轮速度\n"
            "C:\\Windows\\System32\\config\\SAM\n"
        )
        response = self.client.post(DEFAULT_PREFIX + "/suggestions", json={
            "var": {"key": "e" * 32, "name": "speed_left", "type_name": "float"},
            "source_text": evil_source,
        })
        self.assertEqual(response.status_code, 200, response.text)
        self.assertIs(response.json()["persisted"], False)
        # Tables, counts and index/state are unchanged; source text is only data.
        self.assertEqual(self.counts(), before)
        self.assertEqual(self.count(TABLE), 0)
        self.assertEqual(self.core_snapshot(), self.core_before)
        table_exists = self.store.db.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name=?", (TABLE,),
        ).fetchone()[0]
        self.assertEqual(table_exists, 1)
        self.assertEqual(self.get_record().status_code, 404)


# ---------------------------------------------------------------------------
# Permission model: one injected require_edit for all 9 routes (actor fail-closed)
# ---------------------------------------------------------------------------

class AuthAndPermissionTests(AnnotationHttpCase):
    def _full_read_write_flow(self, role, key):
        """Exercise all 9 routes as ``role`` and verify the actor everywhere."""

        headers = headers_for(role)
        expected_actor = "local" if role in (None, "local") else role
        other = "mallory"

        # 8/9. suggestions and /suggest: allowed for local/alice, never persist.
        for path in ("/suggestions", "/suggest"):
            suggested = self.client.post(
                DEFAULT_PREFIX + path,
                json={"var": SUGGEST_VAR, "source_text": SUGGEST_SOURCE},
                headers=headers,
            )
            self.assertEqual(suggested.status_code, 200, suggested.text)
            self.assertIs(suggested.json()["persisted"], False)
        self.assertEqual(self.count(TABLE), 0)
        self.assertEqual(self.count(REVISION_TABLE), 0)

        # 3. PUT create; body author is ignored in favour of the actor.
        created = self.client.put(self.url(key), json={
            "display_name": f"{expected_actor} 创建", "unit": "m/s",
            "author": other, "expected_revision": 0,
        }, headers=headers)
        self.assertEqual(created.status_code, 200, created.text)
        first = created.json()
        self.assertEqual(first["author"], expected_actor)
        self.assertEqual(first["revision"], 1)

        # 4. PUT update.
        self.clock.advance(5)
        updated = self.client.put(self.url(key), json={
            "display_name": f"{expected_actor} 更新", "author": other,
            "expected_revision": 1,
        }, headers=headers)
        self.assertEqual(updated.status_code, 200, updated.text)
        second = updated.json()
        self.assertEqual(second["author"], expected_actor)
        self.assertEqual(second["revision"], 2)

        # 5. POST alias upsert.
        self.clock.advance(5)
        posted = self.client.post(self.url(key), json={
            "tags": ["协作"], "author": other, "expected_revision": 2,
        }, headers=headers)
        self.assertEqual(posted.status_code, 200, posted.text)
        third = posted.json()
        self.assertEqual(third["author"], expected_actor)
        self.assertEqual(third["revision"], 3)

        # 1. GET list (native var_key filter), 2. GET single, 6. GET revisions.
        listing = self.client.get(
            DEFAULT_PREFIX, params={"var_key": key}, headers=headers,
        )
        self.assertEqual(listing.status_code, 200, listing.text)
        self.assertEqual(listing.json()["total"], 1)
        self.assertEqual(listing.json()["items"][0]["annotation"], third)
        single = self.client.get(self.url(key), headers=headers)
        self.assertEqual(single.status_code, 200, single.text)
        self.assertEqual(single.json(), third)
        history = self.client.get(self.url(key, suffix="/revisions"), headers=headers)
        self.assertEqual(history.status_code, 200, history.text)
        self.assertEqual(
            [entry["actor"] for entry in history.json()["items"]],
            [expected_actor, expected_actor, expected_actor],
        )
        self.assertEqual(
            [entry["revision"] for entry in history.json()["items"]], [3, 2, 1],
        )

        # 7. POST restore.
        self.clock.advance(5)
        restored = self.client.post(self.url(key, suffix="/restore"), json={
            "revision": 1, "expected_revision": 3, "author": other,
        }, headers=headers)
        self.assertEqual(restored.status_code, 200, restored.text)
        fourth = restored.json()
        self.assertEqual(fourth["revision"], 4)
        self.assertEqual(fourth["author"], expected_actor)
        self.assertEqual(fourth["display_name"], f"{expected_actor} 创建")

        # 9. DELETE; body author is ignored too.
        deleted = self.client.request(
            "DELETE", self.url(key),
            json={"expected_revision": 4, "author": other}, headers=headers,
        )
        self.assertEqual(deleted.status_code, 200, deleted.text)
        self.assertTrue(deleted.json()["deleted"])
        history = self.client.get(self.url(key, suffix="/revisions"), headers=headers)
        self.assertEqual(history.status_code, 200, history.text)
        items = history.json()["items"]
        self.assertEqual(
            [entry["action"] for entry in items],
            ["delete", "restore", "update", "update", "create"],
        )
        self.assertEqual([entry["actor"] for entry in items], [expected_actor] * 5)
        self.assertEqual(
            [entry["snapshot"]["author"] for entry in items], [expected_actor] * 5,
        )
        self.assertEqual(self.get_record(key, role=role).status_code, 404)

    def test_local_can_use_every_read_and_write_route(self):
        self._full_read_write_flow("local", LEFT)
        self.assertEqual(self.count(TABLE), 0)
        self.assertEqual(self.count(REVISION_TABLE), 5)
        self.assertIsNone(self.annotations.get(BUILD_A, LEFT))

    def test_paired_alice_can_use_every_read_and_write_route(self):
        self._full_read_write_flow("alice", RIGHT)
        self.assertEqual(self.count(TABLE), 0)
        self.assertEqual(self.count(REVISION_TABLE), 5)
        self.assertIsNone(self.annotations.get(BUILD_A, RIGHT))

    def test_reads_call_require_edit_and_ignore_its_actor(self):
        self.assertEqual(self.create(LEFT).status_code, 200)
        calls = []

        def require_edit(request):
            calls.append(request.url.path)
            return "  alice  "

        _app, client = self.make_app(require_edit=require_edit)
        listing = client.get(DEFAULT_PREFIX)
        self.assertEqual(listing.status_code, 200, listing.text)
        single = client.get(self.url(LEFT))
        self.assertEqual(single.status_code, 200, single.text)
        history = client.get(self.url(LEFT, suffix="/revisions"))
        self.assertEqual(history.status_code, 200, history.text)
        self.assertEqual(calls, [
            DEFAULT_PREFIX, self.url(LEFT), self.url(LEFT, suffix="/revisions"),
        ])
        # Reads never rewrite the stored author/actor.
        self.assertEqual(single.json()["author"], "local")
        self.assertEqual(history.json()["items"][0]["actor"], "local")

        # Actor strings are stripped before being stored as author/actor.
        created = client.put(self.url(RIGHT), json={
            "display_name": "strip 测试", "expected_revision": 0,
        })
        self.assertEqual(created.status_code, 200, created.text)
        self.assertEqual(created.json()["author"], "alice")
        self.assertEqual(self.annotations.revisions(BUILD_A, RIGHT)[0]["actor"], "alice")
        self.assertEqual(calls[-1], self.url(RIGHT))

    def test_anonymous_is_denied_403_on_all_nine_routes_without_writing(self):
        self.assertEqual(self.create(LEFT, tags=["既有"]).status_code, 200)
        before_counts = self.counts()
        before_core = self.core_snapshot()
        before_record = self.get_record().json()
        self.clock.advance(10)

        requests = self.route_requests(LEFT)
        self.assertEqual(len(requests), 9)
        self.assertEqual(len({(method, url) for method, url, _ in requests}), 9)
        for method, url, payload in requests:
            with self.subTest(method=method, url=url):
                kwargs = {"headers": headers_for("anonymous")}
                if payload is not None:
                    kwargs["json"] = payload
                response = self.client.request(method, url, **kwargs)
                self.assertEqual(response.status_code, 403, response.text)
                self.assertEqual(response.json(), {"detail": "当前连接只允许查看"})
        self.assertEqual(self.counts(), before_counts)
        self.assertEqual(self.core_snapshot(), before_core)
        self.assertEqual(self.get_record().json(), before_record)
        revisions = self.annotations.revisions(BUILD_A, LEFT)
        self.assertEqual(len(revisions), 1)
        self.assertEqual(revisions[0]["action"], "create")
        # Local access is unaffected afterwards.
        self.assertEqual(self.client.get(DEFAULT_PREFIX).json()["total"], 1)

    def test_unauthorized_role_401_passes_through_on_all_nine_routes(self):
        self.assertEqual(self.create(LEFT).status_code, 200)
        before_counts = self.counts()
        before_record = self.get_record().json()
        self.clock.advance(10)
        for method, url, payload in self.route_requests(LEFT):
            with self.subTest(method=method, url=url):
                kwargs = {"headers": headers_for("unauthorized")}
                if payload is not None:
                    kwargs["json"] = payload
                response = self.client.request(method, url, **kwargs)
                self.assertEqual(response.status_code, 401, response.text)
                self.assertEqual(response.json(), {"detail": "未认证"})
        self.assertEqual(self.counts(), before_counts)
        self.assertEqual(self.get_record().json(), before_record)
        self.assertEqual(len(self.annotations.revisions(BUILD_A, LEFT)), 1)

    def test_injected_auth_http_exception_passes_through_unchanged(self):
        def deny_401(request):
            raise HTTPException(401, "未认证")

        _app, client = self.make_app(require_edit=deny_401)
        for method, url, payload in self.route_requests(LEFT):
            with self.subTest(method=method, url=url):
                kwargs = {}
                if payload is not None:
                    kwargs["json"] = payload
                response = client.request(method, url, **kwargs)
                self.assertEqual(response.status_code, 401, response.text)
                self.assertEqual(response.json(), {"detail": "未认证"})
        self.assertEqual(self.count(TABLE), 0)
        self.assertEqual(self.count(REVISION_TABLE), 0)

        # Every HTTPException status/detail is returned untouched, on reads too.
        def deny_with_403(request):
            raise HTTPException(403, "读取被策略拒绝")

        _app2, client2 = self.make_app(require_edit=deny_with_403)
        for route_url in (DEFAULT_PREFIX, self.url(LEFT),
                          self.url(LEFT, suffix="/revisions")):
            with self.subTest(url=route_url):
                denied = client2.get(route_url)
                self.assertEqual(denied.status_code, 403, denied.text)
                self.assertEqual(denied.json(), {"detail": "读取被策略拒绝"})
        self.assertEqual(self.count(TABLE), 0)
        self.assertEqual(self.count(REVISION_TABLE), 0)

    def test_author_is_actor_on_restore_and_delete(self):
        created = self.client.put(self.url(LEFT), json={
            "display_name": "alice 创建", "author": "mallory", "expected_revision": 0,
        }, headers=headers_for("alice"))
        self.assertEqual(created.status_code, 200, created.text)
        self.assertEqual(created.json()["author"], "alice")

        restored = self.client.post(self.url(LEFT, suffix="/restore"), json={
            "revision": 1, "expected_revision": 1, "author": "mallory",
        }, headers=headers_for("alice"))
        self.assertEqual(restored.status_code, 200, restored.text)
        self.assertEqual(restored.json()["author"], "alice")
        self.assertEqual(restored.json()["revision"], 2)

        deleted = self.client.request(
            "DELETE", self.url(LEFT),
            json={"expected_revision": 2, "author": "mallory"},
            headers=headers_for("alice"),
        )
        self.assertEqual(deleted.status_code, 200, deleted.text)
        self.assertTrue(deleted.json()["deleted"])

        revisions = self.annotations.revisions(BUILD_A, LEFT)
        self.assertEqual([entry["action"] for entry in revisions],
                         ["delete", "restore", "create"])
        self.assertEqual([entry["actor"] for entry in revisions], ["alice", "alice", "alice"])
        self.assertEqual(revisions[0]["snapshot"]["author"], "alice")
        self.assertEqual(revisions[1]["snapshot"]["author"], "alice")
        self.assertEqual(revisions[2]["snapshot"]["author"], "alice")


class ActorFailClosedTests(AnnotationHttpCase):
    """``require_edit`` must synchronously return a non-empty string actor."""

    BAD_ACTORS = (
        ("none", None),
        ("false", False),
        ("true", True),
        ("empty", ""),
        ("blank", "   "),
        ("zero", 0),
        ("int", 123),
        ("bytes", b"local"),
        ("list", ["local"]),
        ("dict", {"actor": "local"}),
        ("object", object()),
    )

    def test_invalid_actor_return_values_fail_closed_500_and_never_write(self):
        for label, value in self.BAD_ACTORS:
            with self.subTest(actor=label):
                _app, client = self.make_app(
                    require_edit=lambda request, value=value: value,
                )
                before_counts = self.counts()
                listing = client.get(DEFAULT_PREFIX)
                self.assertEqual(listing.status_code, 500, listing.text)
                self.assertEqual(listing.json(), {"detail": "授权依赖未返回有效主体"})
                write = client.put(self.url(LEFT), json={
                    "display_name": "x", "expected_revision": 0,
                })
                self.assertEqual(write.status_code, 500, write.text)
                self.assertEqual(write.json(), {"detail": "授权依赖未返回有效主体"})
                suggest = client.post(DEFAULT_PREFIX + "/suggestions", json={
                    "var": {"name": "a"}, "source_text": "",
                })
                self.assertEqual(suggest.status_code, 500, suggest.text)
                self.assertEqual(suggest.json(), {"detail": "授权依赖未返回有效主体"})
                self.assertEqual(self.counts(), before_counts)
                self.assertEqual(self.count(TABLE), 0)
                self.assertEqual(self.count(REVISION_TABLE), 0)
                self.assertIsNone(self.annotations.get(BUILD_A, LEFT))
                self.assertIsNone(self.annotations.get(BUILD_A, RIGHT))

    def test_invalid_actor_blocks_every_route_before_any_db_work(self):
        self.assertEqual(self.create(LEFT, role="alice").status_code, 200)
        before_counts = self.counts()
        before_core = self.core_snapshot()
        before_record = self.get_record().json()
        self.clock.advance(10)

        _app, client = self.make_app(require_edit=lambda request: None)
        requests = self.route_requests(LEFT)
        self.assertEqual(len(requests), 9)
        for method, url, payload in requests:
            with self.subTest(method=method, url=url):
                kwargs = {"json": payload} if payload is not None else {}
                response = client.request(method, url, **kwargs)
                self.assertEqual(response.status_code, 500, response.text)
                self.assertEqual(response.json(), {"detail": "授权依赖未返回有效主体"})
        self.assertEqual(self.counts(), before_counts)
        self.assertEqual(self.core_snapshot(), before_core)
        self.assertEqual(self.get_record().json(), before_record)
        self.assertEqual(self.get_record(role="alice").json(), before_record)
        revisions = self.annotations.revisions(BUILD_A, LEFT)
        self.assertEqual(len(revisions), 1)
        self.assertEqual(revisions[0]["actor"], "alice")
        self.assertEqual(revisions[0]["snapshot"]["author"], "alice")

    def test_async_require_edit_fails_closed_and_closes_coroutine_without_warning(self):
        async def async_require_edit(request):
            return "local"

        _app, client = self.make_app(require_edit=async_require_edit)
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            for method, url, payload in self.route_requests(LEFT):
                with self.subTest(method=method, url=url):
                    kwargs = {"json": payload} if payload is not None else {}
                    response = client.request(method, url, **kwargs)
                    self.assertEqual(response.status_code, 500, response.text)
                    self.assertEqual(response.json(), {"detail": "授权依赖未返回有效主体"})
            gc.collect()
        never_awaited = [
            str(item.message) for item in caught if "never awaited" in str(item.message)
        ]
        self.assertEqual(never_awaited, [])
        self.assertEqual(self.count(TABLE), 0)
        self.assertEqual(self.count(REVISION_TABLE), 0)

    def test_awaitable_actor_is_closed_and_rejected(self):
        class ClosableAwaitable:
            def __init__(self):
                self.closed = 0

            def __await__(self):
                return iter(())

            def close(self):
                self.closed += 1

        token = ClosableAwaitable()

        def require_edit(request):
            return token

        _app, client = self.make_app(require_edit=require_edit)
        listing = client.get(DEFAULT_PREFIX)
        self.assertEqual(listing.status_code, 500, listing.text)
        self.assertEqual(listing.json(), {"detail": "授权依赖未返回有效主体"})
        self.assertEqual(token.closed, 1)
        write = client.put(self.url(LEFT), json={
            "display_name": "x", "expected_revision": 0,
        })
        self.assertEqual(write.status_code, 500, write.text)
        self.assertEqual(write.json(), {"detail": "授权依赖未返回有效主体"})
        self.assertEqual(token.closed, 2)
        self.assertEqual(self.count(TABLE), 0)
        self.assertEqual(self.count(REVISION_TABLE), 0)


# ---------------------------------------------------------------------------
# Error mapping (busy/500), injection variants, body limits, injection safety
# ---------------------------------------------------------------------------

class ErrorMappingAndInjectionTests(AnnotationHttpCase):
    def test_worker_releases_companion_on_success_and_failure(self):
        service = self.annotations
        close = service.close
        calls = []

        def tracked_close():
            companion = getattr(service._local, "connection", None)
            close()
            calls.append((threading.get_ident(), companion, service._local.connection))

        def failed_read(*args, **kwargs):
            service._conn()
            raise sqlite3.OperationalError("database is locked")

        with swapped(service, "close", tracked_close):
            self.assertEqual(self.client.get(DEFAULT_PREFIX).status_code, 200)
            with swapped(service, "search", failed_read):
                self.assertEqual(self.client.get(DEFAULT_PREFIX).status_code, 503)
        self.assertEqual(len(calls), 2)
        for owner, companion, after in calls:
            self.assertNotEqual(owner, threading.get_ident())
            self.assertIsInstance(companion, sqlite3.Connection)
            self.assertIsNone(after)
        self.assertIs(service._conn(), self.store.db)
        self.assertEqual(self.count(TABLE), 0)

    def test_busy_sqlite_error_maps_to_503(self):
        def busy(*args, **kwargs):
            raise sqlite3.OperationalError("database is locked")

        with swapped(self.annotations, "upsert", busy):
            response = self.client.put(self.url(LEFT), json={
                "display_name": "x", "expected_revision": 0,
            })
            self.assertEqual(response.status_code, 503, response.text)
            self.assertEqual(response.json(), {
                "detail": "标注库繁忙，请稍后重试", "code": "busy",
            })
        self.assertEqual(self.get_record().status_code, 404)
        self.assertEqual(self.count(TABLE), 0)
        # Once the lock clears, the same request succeeds.
        self.assertEqual(self.create(LEFT).status_code, 200)

        with swapped(self.annotations, "search", busy):
            listed = self.client.get(DEFAULT_PREFIX)
            self.assertEqual(listed.status_code, 503, listed.text)
            self.assertEqual(listed.json()["code"], "busy")

        def table_locked(*args, **kwargs):
            raise sqlite3.OperationalError("database table is locked")

        with swapped(self.annotations, "get", table_locked):
            single = self.client.get(self.url(LEFT))
            self.assertEqual(single.status_code, 503, single.text)
            self.assertEqual(single.json()["code"], "busy")
        self.assertEqual(self.get_record().status_code, 200)
        self.assertEqual(self.count(REVISION_TABLE), 1)

    def test_non_busy_sqlite_errors_and_unexpected_errors_are_500(self):
        def broken(*args, **kwargs):
            raise sqlite3.OperationalError("no such table: variable_annotations")

        with swapped(self.annotations, "upsert", broken):
            response = self.client.put(self.url(LEFT), json={
                "display_name": "x", "expected_revision": 0,
            })
            self.assertEqual(response.status_code, 500, response.text)
            self.assertNotIn("标注库繁忙", response.text)
            self.assertNotIn("busy", response.text.casefold())
        self.assertEqual(self.count(TABLE), 0)

        def boom(*args, **kwargs):
            raise RuntimeError("boom-secret-message")

        with swapped(self.annotations, "search", boom):
            response = self.client.get(DEFAULT_PREFIX)
            self.assertEqual(response.status_code, 500, response.text)
            self.assertNotIn("boom-secret-message", response.text)
            self.assertNotIn("标注库繁忙", response.text)
        # The service still works after the injected fault is removed.
        self.assertEqual(self.create(LEFT).status_code, 200)
        self.assertEqual(self.get_record().status_code, 200)

    def test_plain_value_error_maps_to_500_and_hides_internal_text(self):
        # Only AnnotationValidationError maps to 422.  A plain ValueError --
        # from the data layer, the auth dependency or the body reader -- is an
        # unexpected bug: normal 500 handling, no 422, no echoed exception text.
        secret = "internal-value-error-secret-7f3a"
        before_counts = self.counts()

        def bad_search(*args, **kwargs):
            raise ValueError(secret)

        with swapped(self.annotations, "search", bad_search):
            response = self.client.get(DEFAULT_PREFIX)
            self.assertEqual(response.status_code, 500, response.text)
            self.assertNotIn(secret, response.text)
            self.assertNotIn("标注库繁忙", response.text)
        self.assertEqual(self.counts(), before_counts)

        def bad_upsert(*args, **kwargs):
            raise ValueError(secret)

        with swapped(self.annotations, "upsert", bad_upsert):
            write = self.client.put(self.url(LEFT), json={
                "display_name": "x", "expected_revision": 0,
            })
            self.assertEqual(write.status_code, 500, write.text)
            self.assertNotIn(secret, write.text)
        self.assertEqual(self.counts(), before_counts)
        self.assertEqual(self.count(TABLE), 0)
        self.assertEqual(self.count(REVISION_TABLE), 0)

        def bad_auth(request):
            raise ValueError(secret)

        _app, client = self.make_app(require_edit=bad_auth)
        auth_read = client.get(DEFAULT_PREFIX)
        self.assertEqual(auth_read.status_code, 500, auth_read.text)
        self.assertNotIn(secret, auth_read.text)
        auth_write = client.put(self.url(LEFT), json={
            "display_name": "x", "expected_revision": 0,
        })
        self.assertEqual(auth_write.status_code, 500, auth_write.text)
        self.assertNotIn(secret, auth_write.text)

        async def bad_body(request, maximum):
            raise ValueError(secret)

        _app2, client2 = self.make_app(bounded_body=bad_body)
        body_error = client2.put(self.url(LEFT), json={
            "display_name": "x", "expected_revision": 0,
        })
        self.assertEqual(body_error.status_code, 500, body_error.text)
        self.assertNotIn(secret, body_error.text)
        self.assertEqual(self.count(TABLE), 0)

        # Control: AnnotationValidationError (a ValueError subclass) still maps
        # to 422, and the service recovers once the injected fault is removed.
        self.assertEqual(self.create(LEFT).status_code, 200)
        invalid = self.client.put(self.url(LEFT), json={
            "display_name": "a\nb", "expected_revision": 1,
        })
        self.assertEqual(invalid.status_code, 422, invalid.text)
        self.assertEqual(self.get_record().status_code, 200)

    def test_missing_state_returns_500_and_state_can_be_attached_lazily(self):
        app, client = self.make_app(annotations=None)
        missing = client.get(DEFAULT_PREFIX)
        self.assertEqual(missing.status_code, 500, missing.text)
        self.assertEqual(missing.json(), {"detail": "标注服务未初始化"})
        for method, url, payload in (
            ("GET", self.url(LEFT), None),
            ("GET", self.url(LEFT, suffix="/revisions"), None),
            ("PUT", self.url(LEFT), {"display_name": "x", "expected_revision": 0}),
            ("DELETE", self.url(LEFT), None),
            ("POST", self.url(LEFT, suffix="/restore"), {"revision": 1}),
            ("POST", DEFAULT_PREFIX + "/suggestions",
             {"var": {"name": "a"}, "source_text": ""}),
        ):
            with self.subTest(method=method, url=url):
                kwargs = {"json": payload} if payload is not None else {}
                response = client.request(method, url, **kwargs)
                if url.endswith("/suggestions"):
                    # Suggest is pure and does not resolve the DB at all.
                    self.assertEqual(response.status_code, 200, response.text)
                else:
                    self.assertEqual(response.status_code, 500, response.text)
                    self.assertEqual(response.json(), {"detail": "标注服务未初始化"})

        # The documented wiring: assign app.state.annotations in the lifespan.
        app.state.annotations = self.annotations
        self.assertEqual(client.get(DEFAULT_PREFIX).json()["total"], 0)
        created = client.put(self.url(LEFT), json={
            "display_name": "懒解析成功", "expected_revision": 0,
        })
        self.assertEqual(created.status_code, 200, created.text)
        self.assertEqual(client.get(self.url(LEFT)).json(), created.json())

    def test_callable_and_invalid_annotations_injection(self):
        _app, client = self.make_app(annotations=lambda: self.annotations)
        created = client.put(self.url(LEFT), json={
            "display_name": "callable 注入", "expected_revision": 0,
        })
        self.assertEqual(created.status_code, 200, created.text)
        self.assertEqual(client.get(self.url(LEFT)).json(), created.json())

        _app2, client2 = self.make_app(annotations=object())
        invalid = client2.get(DEFAULT_PREFIX)
        self.assertEqual(invalid.status_code, 500, invalid.text)
        self.assertEqual(invalid.json(), {"detail": "标注服务未初始化"})

        _app3, client3 = self.make_app(annotations=lambda: None)
        empty_factory = client3.get(DEFAULT_PREFIX)
        self.assertEqual(empty_factory.status_code, 500, empty_factory.text)
        self.assertEqual(empty_factory.json(), {"detail": "标注服务未初始化"})

    def test_factory_argument_validation_and_documented_caps(self):
        with self.assertRaises(TypeError):
            create_annotation_router(require_edit=None)
        with self.assertRaises(TypeError):
            create_annotation_router(self.annotations, require_edit="not-callable")
        with self.assertRaises(TypeError):
            create_annotation_router(self.annotations)  # require_edit is mandatory
        # Removed prototype-only auth knobs (read_principal / read_guard) are
        # rejected outright instead of being silently ignored.
        for legacy in ({"read_principal": "x"}, {"read_guard": 5},
                       {"read_principal": lambda request: None}):
            with self.subTest(legacy=list(legacy)), self.assertRaises(TypeError):
                create_annotation_router(
                    self.annotations, require_edit=lambda request: "local", **legacy,
                )
        with self.assertRaises(TypeError):
            create_annotation_router(
                self.annotations, require_edit=lambda request: "local", bounded_body=5,
            )
        for kwargs in (
            {"prefix": "api/v1"}, {"max_body_bytes": 0},
            {"max_suggest_body_bytes": True}, {"max_suggest_body_bytes": -1},
        ):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                create_annotation_router(
                    self.annotations, require_edit=lambda request: "local", **kwargs,
                )
        self.assertEqual(MAX_ANNOTATION_BODY_BYTES, 1024 * 1024)
        self.assertEqual(MAX_SUGGEST_BODY_BYTES, 8 * 1024 * 1024)
        # Worst case: 500,000 non-BMP chars escaped as 12 ASCII bytes each
        # (surrogate pair, 6 bytes per \uXXXX escape) = 6,000,000 bytes.
        self.assertGreaterEqual(MAX_SUGGEST_BODY_BYTES, 12 * MAX_SOURCE_TEXT + 64 * 1024)
        self.assertEqual(12 * MAX_SOURCE_TEXT, 6_000_000)

        router = create_annotation_router(
            self.annotations, require_edit=lambda request: "local",
            prefix="/api/v2/annotations/",
        )
        self.assertTrue(router.routes)
        for route in router.routes:
            self.assertTrue(route.path.startswith("/api/v2/annotations"), route.path)
            self.assertNotIn("//", route.path)
            self.assertNotIn("/api/v1/annotations", route.path)

    def test_injected_bounded_body_is_used_and_its_errors_pass_through(self):
        seen = []

        async def spy(request, maximum):
            seen.append(maximum)
            return await request.body()

        _app, client = self.make_app(
            bounded_body=spy, max_body_bytes=4096, max_suggest_body_bytes=16384,
        )
        created = client.put(self.url(LEFT), json={
            "display_name": "spy", "expected_revision": 0,
        })
        self.assertEqual(created.status_code, 200, created.text)
        suggested = client.post(DEFAULT_PREFIX + "/suggestions", json={
            "var": {"name": "a"}, "source_text": "",
        })
        self.assertEqual(suggested.status_code, 200, suggested.text)
        self.assertIn(4096, seen)
        self.assertIn(16384, seen)

        async def deny(request, maximum):
            raise HTTPException(413, "上传超出限制")

        _app2, client2 = self.make_app(bounded_body=deny)
        write = client2.put(self.url(RIGHT), json={
            "display_name": "y", "expected_revision": 0,
        })
        self.assertEqual(write.status_code, 413, write.text)
        self.assertEqual(write.json(), {"detail": "上传超出限制"})
        suggest = client2.post(DEFAULT_PREFIX + "/suggestions", json={
            "var": {"name": "a"}, "source_text": "",
        })
        self.assertEqual(suggest.status_code, 413, suggest.text)
        self.assertEqual(suggest.json(), {"detail": "上传超出限制"})
        self.assertEqual(self.count(TABLE), 1)
        self.assertEqual(self.count(REVISION_TABLE), 1)

    def test_sql_injection_strings_are_inert(self):
        self.create(LEFT)
        snapshot = (self.counts(), self.core_snapshot())

        listing = self.client.get(DEFAULT_PREFIX, params={"query": "' OR 1=1 --"})
        self.assertEqual(listing.status_code, 200, listing.text)
        self.assertEqual(listing.json()["total"], 0)
        tag = self.client.get(DEFAULT_PREFIX, params={"tag": "x' OR '1'='1"})
        self.assertEqual(tag.status_code, 200, tag.text)
        self.assertEqual(tag.json()["total"], 0)
        file = self.client.get(DEFAULT_PREFIX, params={"file": "'; DROP TABLE idx; --"})
        self.assertEqual(file.status_code, 200, file.text)
        self.assertEqual(file.json()["total"], 0)
        var_key = self.client.get(DEFAULT_PREFIX, params={"var_key": "x'OR'1'='1"})
        self.assertEqual(var_key.status_code, 200, var_key.text)
        self.assertEqual(var_key.json()["total"], 0)

        # SQL-ish text in a path segment is only a bound lookup value -> 404.
        path = f"{DEFAULT_PREFIX}/{BUILD_A}/x'OR'1'='1"
        missing = self.client.get(path)
        self.assertEqual(missing.status_code, 404, missing.text)
        self.assertEqual(missing.json(), {"detail": "标注不存在"})
        self.assertEqual(self.counts(), snapshot[0])
        self.assertEqual(self.core_snapshot(), snapshot[1])

        # SQL-looking content is stored literally (parameterized) and tables survive.
        evil_tag = "'; DROP TABLE variable_annotations; --"
        updated = self.client.put(self.url(LEFT), json={
            "tags": [evil_tag], "expected_revision": 1,
        })
        self.assertEqual(updated.status_code, 200, updated.text)
        self.assertEqual(updated.json()["tags"], [evil_tag])
        self.assertEqual(updated.json()["revision"], 2)
        self.assertEqual(self.count(TABLE), 1)
        table_exists = self.store.db.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name=?", (TABLE,),
        ).fetchone()[0]
        self.assertEqual(table_exists, 1)
        self.assertEqual(self.get_record().status_code, 200)


# ---------------------------------------------------------------------------
# HTTP-level durability regression: a COMMIT denied by SQLite must not poison
# the following write (no stale transaction / SAVEPOINT, no uncommitted state)
# ---------------------------------------------------------------------------

class CommitFailureRecoveryHttpTests(AnnotationHttpCase):
    def test_first_commit_denied_returns_500_then_retry_is_revision_1_only(self):
        import smartcar_debug.annotations as annotations_module

        real_connect = annotations_module.sqlite3.connect
        state = {"commits": 0, "connects": 0}

        def authorizer(action, arg1, arg2, dbname, source):
            if action == sqlite3.SQLITE_TRANSACTION and str(arg1).upper() == "COMMIT":
                state["commits"] += 1
                if state["commits"] == 1:
                    return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        def connect_with_authorizer(*args, **kwargs):
            conn = real_connect(*args, **kwargs)
            state["connects"] += 1
            conn.set_authorizer(authorizer)
            return conn

        first = second = None
        try:
            # The data layer looks up sqlite3.connect on its module (the shared
            # sqlite3 module) for every new companion connection.  Only the
            # very first COMMIT is denied; everything else is allowed.
            annotations_module.sqlite3.connect = connect_with_authorizer
            first = self.client.put(self.url(LEFT), json={
                "display_name": "第一次提交失败", "tags": ["失败"],
                "expected_revision": 0, "author": "mallory",
            })
            # Retry the same URL with expected_revision=0: the failed
            # transaction must be fully gone, so this creates revision 1.
            second = self.client.put(self.url(LEFT), json={
                "display_name": "第二次提交成功", "tags": ["成功"],
                "expected_revision": 0, "author": "mallory",
            })
        finally:
            annotations_module.sqlite3.connect = real_connect

        # First write: SQLite denied COMMIT -> 500, internal error not echoed.
        self.assertEqual(first.status_code, 500, first.text)
        self.assertNotIn("not authorized", first.text)
        self.assertEqual(state["commits"], 2)
        self.assertGreaterEqual(state["connects"], 1)

        # Second write succeeded from a clean transaction state as revision 1
        # (not revision 2 and not "200 but uncommitted").
        self.assertEqual(second.status_code, 200, second.text)
        record = second.json()
        self.assertEqual(record["revision"], 1)
        self.assertEqual(record["author"], "local")
        self.assertEqual(record["display_name"], "第二次提交成功")
        self.assertEqual(record["tags"], ["成功"])

        # Independent connection, opened only after sqlite3.connect is restored:
        # the database contains only the second write and one "create" revision.
        db_path = self.temp_path / "gateway.sqlite3"
        checker = sqlite3.connect(str(db_path))
        try:
            rows = checker.execute(
                f"SELECT display_name, author, revision FROM {TABLE} "
                "ORDER BY build_id, var_key"
            ).fetchall()
            self.assertEqual(rows, [("第二次提交成功", "local", 1)])
            revisions = checker.execute(
                f"SELECT revision, action, actor FROM {REVISION_TABLE} ORDER BY revision"
            ).fetchall()
            self.assertEqual(revisions, [(1, "create", "local")])
            tag_rows = checker.execute(
                f"SELECT tag FROM {TAG_TABLE} ORDER BY tag"
            ).fetchall()
            self.assertEqual(tag_rows, [("成功",)])
        finally:
            checker.close()

        # The live instance agrees and keeps working from revision 1.
        self.assertEqual(self.annotations.get(BUILD_A, LEFT)["revision"], 1)
        history = self.annotations.revisions(BUILD_A, LEFT)
        self.assertEqual(
            [(entry["revision"], entry["action"]) for entry in history],
            [(1, "create")],
        )
        self.assertEqual(self.get_record().json(), record)
        self.clock.advance(10)
        third = self.client.put(self.url(LEFT), json={
            "display_name": "第三次更新", "expected_revision": 1,
        })
        self.assertEqual(third.status_code, 200, third.text)
        self.assertEqual(third.json()["revision"], 2)
        self.assertEqual(third.json()["author"], "local")


# ---------------------------------------------------------------------------
# Route surface, concurrency and persistence across instances
# ---------------------------------------------------------------------------

class ConcurrencyPersistenceAndSurfaceTests(AnnotationHttpCase):
    def test_router_surface_paths_and_methods(self):
        router = create_annotation_router(self.annotations, require_edit=lambda request: "local")
        surface = {(method, route.path) for route in router.routes for method in route.methods}
        expected = {
            ("GET", DEFAULT_PREFIX),
            ("POST", DEFAULT_PREFIX + "/suggest"),
            ("POST", DEFAULT_PREFIX + "/suggestions"),
            ("GET", DEFAULT_PREFIX + "/{build_id}/{var_key}/revisions"),
            ("POST", DEFAULT_PREFIX + "/{build_id}/{var_key}/restore"),
            ("GET", DEFAULT_PREFIX + "/{build_id}/{var_key}"),
            ("PUT", DEFAULT_PREFIX + "/{build_id}/{var_key}"),
            ("POST", DEFAULT_PREFIX + "/{build_id}/{var_key}"),
            ("DELETE", DEFAULT_PREFIX + "/{build_id}/{var_key}"),
        }
        self.assertEqual(surface, expected)
        self.assertEqual(len(router.routes), 9)
        self.assertEqual(DEFAULT_PREFIX, "/api/v1/annotations")

    def test_two_concurrent_puts_with_same_expected_revision_one_wins_one_conflicts(self):
        first = self.create(LEFT)
        self.assertEqual(first.status_code, 200, first.text)

        def send(name):
            # Each thread gets its own TestClient/portal; both hit the same
            # router and the same shared VariableAnnotations instance.
            with TestClient(self.app, raise_server_exceptions=False) as client:
                return client.put(self.url(LEFT), json={
                    "display_name": name, "expected_revision": 1,
                })

        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(send, "并发甲"), pool.submit(send, "并发乙")]
            results = [future.result(timeout=60) for future in futures]

        statuses = sorted(response.status_code for response in results)
        self.assertEqual(statuses, [200, 409], [(r.status_code, r.text[:300]) for r in results])
        winner = next(response for response in results if response.status_code == 200).json()
        loser = next(response for response in results if response.status_code == 409).json()
        self.assertEqual(winner["revision"], 2)
        self.assertIn(winner["display_name"], ("并发甲", "并发乙"))
        self.assertEqual(loser["code"], "revision_mismatch")
        self.assertEqual(loser["existing"], winner)
        self.assertIn("期望版本 1", loser["detail"])
        self.assertIn("当前版本 2", loser["detail"])

        current = self.get_record().json()
        self.assertEqual(current, winner)
        revisions = self.annotations.revisions(BUILD_A, LEFT)
        self.assertEqual([entry["revision"] for entry in revisions], [2, 1])
        self.assertEqual([entry["action"] for entry in revisions], ["update", "create"])
        self.assertEqual(self.count(TABLE), 1)

    def test_state_persists_across_store_and_router_instances(self):
        first = self.create(LEFT)
        self.assertEqual(first.status_code, 200, first.text)
        self.clock.advance(10)
        second = self.client.put(self.url(LEFT), json={
            "display_name": "第二版", "expected_revision": 1,
        })
        self.assertEqual(second.status_code, 200, second.text)
        second_record = second.json()

        # A second Store/VariableAnnotations/APIRouter over the same SQLite file
        # stands in for a gateway restart (the data layer has no in-memory cache).
        second_store = Store(self.temp_path)
        self.addCleanup(second_store.db.close)
        second_annotations = VariableAnnotations(second_store, clock=self.clock)
        self.addCleanup(second_annotations.close)
        _app, client = self.make_app(annotations=second_annotations)

        fetched = client.get(self.url(LEFT))
        self.assertEqual(fetched.status_code, 200, fetched.text)
        self.assertEqual(fetched.json(), second_record)
        history = client.get(self.url(LEFT, suffix="/revisions"))
        self.assertEqual(history.status_code, 200, history.text)
        self.assertEqual([entry["revision"] for entry in history.json()["items"]], [2, 1])
        self.assertEqual(history.json()["items"][0]["snapshot"], second_record)

        self.clock.advance(10)
        third = client.put(self.url(LEFT), json={
            "unit": "km/h", "expected_revision": 2,
        })
        self.assertEqual(third.status_code, 200, third.text)
        third_record = third.json()
        self.assertEqual(third_record["revision"], 3)
        self.assertEqual(third_record["author"], "local")
        # The first instance/connection observes the committed write too.
        self.assertEqual(self.get_record().json(), third_record)
        self.assertEqual([entry["revision"] for entry in self.annotations.revisions(BUILD_A, LEFT)],
                         [3, 2, 1])
