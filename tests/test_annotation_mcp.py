"""Tests for the standalone annotation MCP tool prototype.

Only a temporary ``Store`` / SQLite database and plain Python callables are
used.  No serial port, real board, MCU LOG, network, MCP SDK or external model
is involved.  The tests call the handlers directly (and through
``AnnotationToolkit.call_tool``) -- they do not claim that the tools are
registered in ``mcp_tools.py`` / ``mcp_server.py`` yet.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "gateway") not in sys.path:
    sys.path.insert(0, str(ROOT / "gateway"))

from smartcar_debug.annotation_mcp import (  # noqa: E402
    ALL_ANNOTATION_TOOL_NAMES,
    ANNOTATION_SEMANTICS,
    ANNOTATION_TOOL_NAMES,
    ANNOTATION_TOOL_SPECS,
    ANNOTATION_WRITE_TOOL_NAME,
    AnnotationGrantError,
    AnnotationToolkit,
    annotation_tool_definitions,
    annotation_tool_specs,
    build_annotation_handlers,
    load_annotation_grants,
    validate_annotation_grant,
)
from smartcar_debug.annotations import (  # noqa: E402
    TABLE,
    TAG_TABLE,
    REVISION_TABLE,
    VariableAnnotations,
)
from smartcar_debug.index import digest  # noqa: E402
from smartcar_debug.mcp_tools import TOOL_NAMES as MCP_TOOL_NAMES  # noqa: E402
from smartcar_debug.mcp_tools import ToolError  # noqa: E402
from smartcar_debug.store import Store  # noqa: E402


BUILD_A = "a" * 32
BUILD_B = "b" * 32
ORPHAN_KEY = "f" * 32
UNKNOWN_KEY = "9" * 32

# name, project-relative file, type_name, encoding
SPECS = (
    ("speed_left", "control/speed_control.c", "float", "float"),
    ("speed_right", "control/speed_control.c", "float", "float"),
    ("battery_voltage", "sensor/battery.c", "float", "float"),
    ("drive_mode", "control/mode.c", "mode_t", "unsigned"),
    ("speed_pid.kp", "control/pid.c", "float", "float"),
    ("unannotated_temp", "sensor/temp.c", "float", "float"),
)

SOURCE_LEFT = "// 左轮实际速度，单位: m/s，范围: -5 ~ 5\nfloat speed_left = 0.0f;\n"
SOURCE_RIGHT = "// 右轮实际速度，单位: m/s，范围: -5 ~ 5\nfloat speed_right = 0.0f;\n"
SOURCE_TEMP = "// 板载温度读数，单位: °C\nfloat unannotated_temp = 0.0f;\n"


class FakeClock:
    def __init__(self, start=1_700_000_000_000):
        self.value = start

    def __call__(self):
        return self.value

    def advance(self, ms=1):
        self.value += ms
        return self.value


def variable_key(build_id, name):
    return hashlib.sha256(f"{build_id}:{name}".encode("utf-8")).hexdigest()[:32]


def make_index(build_id, specs=SPECS):
    variables = []
    for index, (name, file_name, type_name, encoding) in enumerate(specs):
        variables.append({
            "key": variable_key(build_id, name), "name": name, "file": file_name,
            "unit": "", "scope": "global", "line": index + 1,
            "address": 0x20000000 + index * 4, "size": 4, "encoding": encoding,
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


def grant_document(**overrides):
    document = {
        "version": 1,
        "grant_id": "ann-grant-1",
        "operator": "alice",
        "build_id": BUILD_A,
        "var_keys": ["var-1"],
        "max_writes": 2,
        "expires_at": 2_000_000_000_000,
        "note": "unit-test human grant",
    }
    document.update(overrides)
    return document


# ---------------------------------------------------------------------------
# Definitions / injection (no database)
# ---------------------------------------------------------------------------


class ToolDefinitionTests(unittest.TestCase):
    def test_read_only_definitions_are_three_tools_with_schemas(self):
        definitions = annotation_tool_definitions()
        self.assertEqual([item["name"] for item in definitions], list(ANNOTATION_TOOL_NAMES))
        self.assertEqual(
            ANNOTATION_TOOL_NAMES,
            ("smartcar_search_annotations", "smartcar_get_annotation",
             "smartcar_suggest_annotation"),
        )
        self.assertNotIn(ANNOTATION_WRITE_TOOL_NAME, [item["name"] for item in definitions])
        for item in definitions:
            self.assertTrue(item["description"])
            schema = item["inputSchema"]
            self.assertEqual(schema["type"], "object")
            self.assertFalse(schema["additionalProperties"])
            self.assertIsInstance(schema["properties"], dict)
        required = {item["name"]: set(item["inputSchema"].get("required", []))
                    for item in definitions}
        self.assertEqual(required["smartcar_search_annotations"], set())
        self.assertEqual(required["smartcar_get_annotation"], {"build_id", "var_key"})
        self.assertEqual(required["smartcar_suggest_annotation"],
                         {"build_id", "var_key", "source_text"})

    def test_specs_are_dicts_with_handler_names_and_methods_exist(self):
        self.assertEqual(tuple(ANNOTATION_TOOL_SPECS), ANNOTATION_TOOL_NAMES)
        for name, spec in ANNOTATION_TOOL_SPECS.items():
            self.assertIsInstance(spec["handler"], str)
            self.assertTrue(callable(getattr(AnnotationToolkit, spec["handler"], None)), name)
        self.assertNotIn(ANNOTATION_WRITE_TOOL_NAME, ANNOTATION_TOOL_SPECS)
        # Unknown / misspelled tool names are rejected by the definitions too.
        self.assertEqual(tuple(annotation_tool_specs()),
                         ("smartcar_search_annotations", "smartcar_get_annotation",
                          "smartcar_suggest_annotation"))

    def test_write_tool_only_in_opt_in_definitions(self):
        definitions = annotation_tool_definitions(include_write=True)
        self.assertEqual([item["name"] for item in definitions],
                         list(ALL_ANNOTATION_TOOL_NAMES))
        write = definitions[-1]
        self.assertEqual(write["name"], ANNOTATION_WRITE_TOOL_NAME)
        self.assertEqual(
            write["inputSchema"]["required"],
            ["build_id", "var_key", "grant_id", "expected_revision", "fields", "confidence"],
        )
        fields_schema = write["inputSchema"]["properties"]["fields"]
        self.assertEqual(set(fields_schema["properties"]),
                         {"display_name", "description", "unit", "range",
                          "enum_labels", "tags"})
        self.assertNotIn("force", write["inputSchema"]["properties"])
        self.assertNotIn("provenance", write["inputSchema"]["properties"])
        self.assertNotIn("author", write["inputSchema"]["properties"])
        self.assertNotIn(ANNOTATION_WRITE_TOOL_NAME, dict(annotation_tool_specs()))
        self.assertIn(ANNOTATION_WRITE_TOOL_NAME, annotation_tool_specs(include_write=True))

    def test_definitions_are_fresh_copies(self):
        first = annotation_tool_definitions()
        first[0]["description"] = "mutated"
        first[0]["inputSchema"]["properties"].clear()
        second = annotation_tool_definitions()
        self.assertNotEqual(second[0]["description"], "mutated")
        self.assertIn("query", second[0]["inputSchema"]["properties"])
        self.assertEqual(ANNOTATION_TOOL_SPECS["smartcar_search_annotations"]
                         ["inputSchema"]["properties"].keys(),
                         second[0]["inputSchema"]["properties"].keys())


# ---------------------------------------------------------------------------
# Base fixture: temporary Store + indexes + annotations + toolkit
# ---------------------------------------------------------------------------


class AnnotationMcpTestCase(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.temp_path = Path(temporary.name)
        self.store = Store(self.temp_path)
        self.addCleanup(self._close_store)
        self.store.insert(make_index(BUILD_A), source="tests")
        self.store.insert(make_index(BUILD_B), source="tests")
        self.store.put("keep", {"hello": "world"})
        self.clock = FakeClock()
        self.annotations = VariableAnnotations(self.store, clock=self.clock)
        self.addCleanup(self.annotations.close)
        self.keys = {name: variable_key(BUILD_A, name) for name, *_ in SPECS}
        self.b_keys = {name: variable_key(BUILD_B, name) for name, *_ in SPECS}
        self.toolkit = AnnotationToolkit(self.annotations, clock=self.clock)
        self.handlers = build_annotation_handlers(self.annotations, clock=self.clock)
        self.mcp_tool_names_before = tuple(MCP_TOOL_NAMES)
        self.saved = self._seed()

    def _close_store(self):
        try:
            self.store.db.close()
        except sqlite3.Error:
            pass

    def key(self, name, build_id=BUILD_A):
        return variable_key(build_id, name)

    def _seed(self):
        left = self.annotations.upsert({
            "build_id": BUILD_A, "var_key": self.key("speed_left"),
            "display_name": "左轮实际速度",
            "description": "左侧编码器测量的实际轮速，前进为正",
            "unit": "m/s", "range": {"min": -5, "max": 5},
            "tags": ["速度", "左轮", "编码器"],
            "provenance": "manual", "author": "tester",
        })
        battery = self.annotations.upsert({
            "build_id": BUILD_A, "var_key": self.key("battery_voltage"),
            "display_name": "电池电压", "description": "电池端电压采样",
            "unit": "V", "tags": ["Power", "电源"],
            "provenance": "code-ai", "confidence": 0.8, "author": "heuristic-v1",
        })
        mode = self.annotations.upsert({
            "build_id": BUILD_A, "var_key": self.key("drive_mode"),
            "display_name": "驾驶模式", "description": "当前驾驶模式",
            "enum_labels": {"0": "IDLE", "1": "RUN"}, "tags": ["模式"],
            "provenance": "manual", "author": "tester",
        })
        b_left = self.annotations.upsert({
            "build_id": BUILD_B, "var_key": self.b_keys["speed_left"],
            "display_name": "左轮速度(B构建)", "unit": "m/s", "tags": ["速度"],
            "provenance": "manual", "author": "tester",
        })
        orphan = self.annotations.upsert({
            "build_id": BUILD_A, "var_key": ORPHAN_KEY,
            "display_name": "孤儿标注", "description": "没有索引元数据的标注",
            "tags": ["孤儿"], "provenance": "imported", "author": "import-file",
        })
        return {"left": left, "battery": battery, "mode": mode,
                "b_left": b_left, "orphan": orphan}

    def all_rows(self, table):
        return self.store.db.execute(f"SELECT rowid, * FROM {table} ORDER BY rowid").fetchall()

    def snapshot(self):
        """Exact content of every table the annotation layer touches or reads."""

        return {
            "annotations": self.all_rows(TABLE),
            "tags": self.all_rows(TAG_TABLE),
            "revisions": self.all_rows(REVISION_TABLE),
            "meta": self.all_rows("variable_annotation_meta"),
            "state": self.all_rows("state"),
            "idx": self.all_rows("idx"),
        }

    def annotation_rows(self):
        return self.store.db.execute(f"SELECT COUNT(*) FROM {TABLE}").fetchone()[0]

    def revision_rows(self):
        return self.store.db.execute(f"SELECT COUNT(*) FROM {REVISION_TABLE}").fetchone()[0]

    def write_grant(self, name="annotation-grant.json", **overrides):
        path = self.temp_path / name
        path.write_text(json.dumps(grant_document(**overrides), ensure_ascii=False),
                        encoding="utf-8")
        return path

    def write_toolkit(self, path):
        return AnnotationToolkit(self.annotations, annotate_auth_path=str(path),
                                 clock=self.clock)


# ---------------------------------------------------------------------------
# Search
# ---------------------------------------------------------------------------


class SearchAnnotationTests(AnnotationMcpTestCase):
    def setUp(self):
        super().setUp()
        self.left_var = {
            "key": self.key("speed_left"), "name": "speed_left",
            "file": "control/speed_control.c", "type_name": "float",
            "scope": "global", "line": 1,
        }

    def test_search_returns_annotations_variable_metadata_and_semantics(self):
        result = self.toolkit.call_tool("smartcar_search_annotations", {})
        self.assertTrue(result["ok"])
        self.assertEqual(result["total"], 5)
        self.assertEqual(len(result["items"]), 5)
        self.assertEqual(result["limit"], 50)
        self.assertEqual(result["offset"], 0)
        self.assertFalse(result["has_more"])
        self.assertNotIn("hint", result)
        self.assertEqual(result["query"], {
            "query": None, "build_id": None, "var_key": None, "tag": None,
            "file": None, "provenance": None, "limit": 50, "offset": 0,
        })
        by_key = {(item["annotation"]["build_id"], item["annotation"]["var_key"]): item
                  for item in result["items"]}
        left = by_key[(BUILD_A, self.key("speed_left"))]
        self.assertEqual(left["annotation"], self.saved["left"])
        self.assertEqual(left["variable"], self.left_var)
        orphan = by_key[(BUILD_A, ORPHAN_KEY)]
        self.assertEqual(orphan["annotation"], self.saved["orphan"])
        self.assertIsNone(orphan["variable"])
        semantics = result["annotation_semantics"]
        self.assertEqual(semantics["state"], "current_at_query_time")
        self.assertIs(semantics["is_recording_snapshot"], False)
        self.assertIn("不是录制时快照", semantics["note"])
        self.assertIn("不是 MCU LOG", semantics["vs_mcu_log"])
        self.assertIn("不改变采样", semantics["vs_mcu_log"])
        self.assertEqual(semantics, ANNOTATION_SEMANTICS)

    def test_search_query_cjk_ascii_and_and_semantics(self):
        def keys_for(**kwargs):
            result = self.toolkit.call_tool("smartcar_search_annotations", kwargs)
            return {(item["annotation"]["build_id"], item["annotation"]["var_key"])
                    for item in result["items"]}, result

        # CJK subsequence: 左轮速度 matches 左轮实际速度 (A) and 左轮速度(B构建) (B).
        cjk, result = keys_for(query="左轮速度")
        self.assertEqual(cjk, {(BUILD_A, self.key("speed_left")),
                               (BUILD_B, self.b_keys["speed_left"])})
        self.assertEqual(result["query"]["query"], "左轮速度")
        self.assertEqual(result["total"], 2)
        # AND across whitespace-separated terms.
        self.assertEqual(keys_for(query="左轮 编码器")[0],
                         {(BUILD_A, self.key("speed_left"))})
        self.assertEqual(keys_for(query="左轮 电池")[0], set())
        # Matches index variable metadata (name/file/type/scope), not just label text.
        self.assertEqual(keys_for(query="battery")[0],
                         {(BUILD_A, self.key("battery_voltage"))})
        self.assertEqual(keys_for(query="sensor/battery.c")[0],
                         {(BUILD_A, self.key("battery_voltage"))})
        # ASCII is case-insensitive substring, unit is in the haystack.
        self.assertEqual(keys_for(query="BATTERY")[0],
                         {(BUILD_A, self.key("battery_voltage"))})
        self.assertEqual(keys_for(query="M/S")[0],
                         {(BUILD_A, self.key("speed_left")),
                          (BUILD_B, self.b_keys["speed_left"])})
        # Enum label text is searchable too.
        self.assertEqual(keys_for(query="RUN")[0],
                         {(BUILD_A, self.key("drive_mode"))})
        self.assertEqual(keys_for(query="孤儿")[0], {(BUILD_A, ORPHAN_KEY)})
        # Unannotated variables never show up in annotation search.
        empty, result = keys_for(query="unannotated_temp")
        self.assertEqual(empty, set())
        self.assertIn("只搜索已保存标注", result["hint"])

    def test_search_tag_file_build_and_provenance_filters(self):
        def keys_for(**kwargs):
            result = self.toolkit.call_tool("smartcar_search_annotations", kwargs)
            return {(item["annotation"]["build_id"], item["annotation"]["var_key"])
                    for item in result["items"]}

        left_a = (BUILD_A, self.key("speed_left"))
        left_b = (BUILD_B, self.b_keys["speed_left"])
        battery = (BUILD_A, self.key("battery_voltage"))
        mode = (BUILD_A, self.key("drive_mode"))
        orphan = (BUILD_A, ORPHAN_KEY)

        self.assertEqual(keys_for(tag="速度"), {left_a, left_b})
        self.assertEqual(keys_for(tag=" 速度 "), {left_a, left_b})
        self.assertEqual(keys_for(tag="power"), {battery})       # case-insensitive exact
        self.assertEqual(keys_for(tag="电源"), {battery})
        self.assertEqual(keys_for(tag="速"), set())              # not a substring match
        self.assertEqual(keys_for(file="control/speed_control.c"), {left_a, left_b})
        self.assertEqual(keys_for(file="SPEED_CONTROL.C"), {left_a, left_b})
        self.assertEqual(keys_for(file="control\\speed_control.c"), {left_a, left_b})
        self.assertEqual(keys_for(file="speed_control.c", build_id=BUILD_A), {left_a})
        self.assertEqual(keys_for(file="pid.c"), set())
        self.assertEqual(keys_for(build_id=BUILD_A), {left_a, battery, mode, orphan})
        self.assertEqual(keys_for(build_id=BUILD_B), {left_b})
        self.assertEqual(keys_for(provenance="manual"), {left_a, mode, left_b})
        self.assertEqual(keys_for(provenance="code-ai"), {battery})
        self.assertEqual(keys_for(provenance="imported"), {orphan})
        equal = keys_for(build_id=BUILD_B, tag="速度")
        self.assertEqual(equal, {left_b})
        self.assertEqual(keys_for(file="speed_control", tag="速度", provenance="manual"),
                         {left_a, left_b})
        self.assertEqual(keys_for(file="speed_control", provenance="imported"), set())

    def test_search_exact_var_key_filter_paging_and_query_combination(self):
        def result_for(**kwargs):
            return self.toolkit.call_tool("smartcar_search_annotations", kwargs)

        left_a = self.key("speed_left")
        left_b = self.b_keys["speed_left"]
        one = result_for(var_key=left_a)
        self.assertEqual(one["total"], 1)
        self.assertEqual(len(one["items"]), 1)
        self.assertEqual(one["items"][0]["annotation"]["build_id"], BUILD_A)
        self.assertEqual(one["items"][0]["annotation"]["var_key"], left_a)
        self.assertEqual(one["items"][0]["variable"]["name"], "speed_left")
        self.assertEqual(one["query"]["var_key"], left_a)
        # The exact filter is NOT a prefix/substring query.
        partial = result_for(var_key=left_a[:8])
        self.assertEqual(partial["total"], 0)
        self.assertEqual(partial["items"], [])
        self.assertIn("hint", partial)
        # Combinations: query and tag/file/build/provenance all still apply.
        self.assertEqual(result_for(var_key=left_b, query="左轮")["total"], 1)
        self.assertEqual(result_for(var_key=left_b)["items"][0]["annotation"]["build_id"],
                         BUILD_B)
        self.assertEqual(result_for(var_key=left_a, query="电池")["total"], 0)
        self.assertEqual(result_for(var_key=left_a, tag="左轮")["total"], 1)
        self.assertEqual(result_for(var_key=left_a, tag="模式")["total"], 0)
        self.assertEqual(result_for(var_key=left_a, file="pid.c")["total"], 0)
        # Pagination with var_key=None uses the data layer's paging directly.
        full = result_for(limit=500)
        self.assertEqual(full["total"], 5)
        self.assertEqual(len(full["items"]), 5)
        full_keys = [(item["annotation"]["build_id"], item["annotation"]["var_key"])
                     for item in full["items"]]
        pages, seen = [], []
        for offset in (0, 2, 4):
            page = result_for(limit=2, offset=offset)
            self.assertEqual(page["total"], 5)
            self.assertEqual(page["offset"], offset)
            self.assertEqual(page["limit"], 2)
            pages.append(page["has_more"])
            seen.extend((item["annotation"]["build_id"], item["annotation"]["var_key"])
                        for item in page["items"])
        self.assertEqual(pages, [True, True, False])
        self.assertEqual(seen, full_keys)
        self.assertEqual(len(set(seen)), 5)
        tail = result_for(limit=2, offset=10)
        self.assertEqual(tail["items"], [])
        self.assertEqual(tail["total"], 5)
        self.assertFalse(tail["has_more"])
        # var_key + pagination goes through the wrapper's exact-filter scan.
        second = result_for(var_key=self.key("speed_right"), limit=1, offset=0)
        # speed_right is unannotated, so only verify the empty/page shape here.
        self.assertEqual(second["total"], 0)
        self.assertFalse(second["has_more"])

    def test_search_orphan_only_without_file_filter(self):
        all_orphan = self.toolkit.call_tool("smartcar_search_annotations",
                                           {"tag": "孤儿"})
        self.assertEqual(all_orphan["total"], 1)
        self.assertEqual(all_orphan["items"][0]["variable"], None)
        with_file = self.toolkit.call_tool("smartcar_search_annotations",
                                          {"file": "control/mode.c"})
        self.assertNotIn(ORPHAN_KEY, [item["annotation"]["var_key"]
                                      for item in with_file["items"]])
        self.assertTrue(all(item["variable"] is not None for item in with_file["items"]))

    def test_search_invalid_arguments(self):
        cases = [
            {"limit": 0}, {"limit": 501}, {"limit": True}, {"limit": "10"},
            {"limit": 1.5}, {"offset": -1}, {"offset": True}, {"offset": "0"},
            {"query": 123}, {"query": "x" * 1001},
            {"build_id": "bad id"}, {"build_id": 123}, {"build_id": ""},
            {"var_key": "bad key"}, {"var_key": 123},
            {"tag": 123}, {"file": 123}, {"provenance": "bogus"},
            {"unknown": 1},
        ]
        before = self.snapshot()
        for arguments in cases:
            with self.subTest(arguments=arguments):
                with self.assertRaises(ToolError) as caught:
                    self.toolkit.call_tool("smartcar_search_annotations", arguments)
                self.assertEqual(caught.exception.code, "INVALID_ARGUMENT")
        self.assertEqual(self.snapshot(), before)
        with self.assertRaises(ToolError) as caught:
            self.toolkit.call_tool("smartcar_search_annotations", ["bad"])
        self.assertEqual(caught.exception.code, "INVALID_ARGUMENT")

    def test_search_is_read_only_and_handlers_are_directly_callable(self):
        before = self.snapshot()
        direct = self.handlers["smartcar_search_annotations"]
        result = direct(query="左轮", tag="速度", limit=10)
        self.assertEqual(result["total"], 2)
        self.assertEqual(result["items"][0]["annotation"]["var_key"],
                         self.saved["left"]["var_key"])
        self.toolkit.call_tool("smartcar_search_annotations",
                               {"file": "control/speed_control.c", "var_key": self.key("speed_left")})
        self.toolkit.call_tool("smartcar_search_annotations", {"build_id": BUILD_B})
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.store.get("keep"), {"hello": "world"})


# ---------------------------------------------------------------------------
# Get
# ---------------------------------------------------------------------------


class GetAnnotationTests(AnnotationMcpTestCase):
    def test_get_existing_annotation_and_variable_metadata(self):
        result = self.toolkit.call_tool("smartcar_get_annotation", {
            "build_id": BUILD_A, "var_key": self.key("speed_left"),
        })
        self.assertTrue(result["ok"])
        self.assertTrue(result["found"])
        self.assertEqual(result["build_id"], BUILD_A)
        self.assertEqual(result["var_key"], self.key("speed_left"))
        self.assertEqual(result["annotation"], self.saved["left"])
        self.assertEqual(result["variable"], {
            "key": self.key("speed_left"), "name": "speed_left",
            "file": "control/speed_control.c", "type_name": "float",
            "scope": "global", "line": 1,
        })
        self.assertEqual(result["annotation_semantics"], ANNOTATION_SEMANTICS)
        self.assertNotIn("hint", result)
        self.assertNotIn("warnings", result)
        # Direct handler call returns the same shape.
        direct = self.handlers["smartcar_get_annotation"](
            build_id=BUILD_A, var_key=self.key("drive_mode"))
        self.assertEqual(direct["annotation"]["display_name"], "驾驶模式")
        self.assertEqual(direct["variable"]["name"], "drive_mode")

    def test_get_unannotated_variable_returns_metadata_but_found_false(self):
        result = self.toolkit.call_tool("smartcar_get_annotation", {
            "build_id": BUILD_A, "var_key": self.key("unannotated_temp"),
        })
        self.assertTrue(result["ok"])
        self.assertFalse(result["found"])
        self.assertIsNone(result["annotation"])
        self.assertEqual(result["variable"]["name"], "unannotated_temp")
        self.assertEqual(result["variable"]["file"], "sensor/temp.c")
        self.assertEqual(result["variable"]["key"], self.key("unannotated_temp"))
        self.assertIn("没有已保存的标注", result["hint"])
        self.assertIn("不会被自动保存", result["hint"])

    def test_get_unknown_variable_and_orphan_annotation(self):
        missing = self.toolkit.call_tool("smartcar_get_annotation", {
            "build_id": BUILD_A, "var_key": UNKNOWN_KEY,
        })
        self.assertFalse(missing["found"])
        self.assertIsNone(missing["annotation"])
        self.assertIsNone(missing["variable"])
        self.assertIn("hint", missing)
        orphan = self.toolkit.call_tool("smartcar_get_annotation", {
            "build_id": BUILD_A, "var_key": ORPHAN_KEY,
        })
        self.assertTrue(orphan["found"])
        self.assertEqual(orphan["annotation"], self.saved["orphan"])
        self.assertIsNone(orphan["variable"])
        self.assertEqual(len(orphan["warnings"]), 1)
        self.assertIn("孤儿标注", orphan["warnings"][0])

    def test_get_returns_current_state_not_a_snapshot(self):
        args = {"build_id": BUILD_A, "var_key": self.key("speed_left")}
        self.assertEqual(self.toolkit.call_tool("smartcar_get_annotation", args)
                         ["annotation"]["display_name"], "左轮实际速度")
        updated = self.annotations.upsert({
            "build_id": BUILD_A, "var_key": self.key("speed_left"),
            "display_name": "左轮速度（人工改名）", "tags": ["速度", "左轮", "改名"],
            "provenance": "manual", "author": "tester",
        }, expected_revision=1)
        current = self.toolkit.call_tool("smartcar_get_annotation", args)
        self.assertEqual(current["annotation"]["display_name"], "左轮速度（人工改名）")
        self.assertEqual(current["annotation"]["tags"], ["速度", "左轮", "改名"])
        self.assertEqual(current["annotation"]["revision"], 2)
        self.assertEqual(current["annotation"], updated)
        # The data layer itself reports current-state semantics; no snapshot is frozen.
        self.assertFalse(current["annotation_semantics"]["is_recording_snapshot"])
        self.assertTrue(self.annotations.delete(BUILD_A, self.key("speed_left"),
                                                expected_revision=2, author="tester"))
        after_delete = self.toolkit.call_tool("smartcar_get_annotation", args)
        self.assertFalse(after_delete["found"])
        self.assertIsNone(after_delete["annotation"])
        self.assertIsNotNone(after_delete["variable"])

    def test_get_invalid_arguments(self):
        before = self.snapshot()
        invalid_calls = [
            ("smartcar_get_annotation", {}),
            ("smartcar_get_annotation", {"build_id": BUILD_A}),
            ("smartcar_get_annotation", {"build_id": BUILD_A, "var_key": ""}),
            ("smartcar_get_annotation", {"build_id": BUILD_A, "var_key": "bad key"}),
            ("smartcar_get_annotation", {"build_id": "bad id", "var_key": self.key("speed_left")}),
            ("smartcar_get_annotation", {"build_id": 1, "var_key": self.key("speed_left")}),
            ("smartcar_get_annotation", {"build_id": BUILD_A,
                                         "var_key": "x" * 257}),
            ("smartcar_get_annotation", {"build_id": BUILD_A,
                                         "var_key": self.key("speed_left"), "extra": 1}),
        ]
        for name, arguments in invalid_calls:
            with self.subTest(arguments=arguments):
                with self.assertRaises(ToolError) as caught:
                    self.toolkit.call_tool(name, arguments)
                self.assertEqual(caught.exception.code, "INVALID_ARGUMENT")
        with self.assertRaises(ToolError) as caught:
            self.toolkit.get_annotation(BUILD_A, None)
        self.assertEqual(caught.exception.code, "INVALID_ARGUMENT")
        self.assertEqual(self.snapshot(), before)


# ---------------------------------------------------------------------------
# Suggest (candidates are never persisted)
# ---------------------------------------------------------------------------


class SuggestAnnotationTests(AnnotationMcpTestCase):
    def suggest(self, **kwargs):
        arguments = {"build_id": BUILD_A, "var_key": self.key("speed_left"),
                     "source_text": SOURCE_LEFT}
        arguments.update(kwargs)
        return self.toolkit.call_tool("smartcar_suggest_annotation", arguments)

    def test_suggest_returns_candidate_persisted_false_and_does_not_write(self):
        before = self.snapshot()
        result = self.suggest()
        self.assertTrue(result["ok"])
        self.assertIs(result["persisted"], False)
        self.assertIs(result["requires_confirmation"], True)
        self.assertEqual(result["provenance"], "code-ai")
        self.assertEqual(result["generator"], "heuristic-v1")
        self.assertEqual(result["build_id"], BUILD_A)
        self.assertEqual(result["var_key"], self.key("speed_left"))
        self.assertEqual(len(result["candidates"]), 1)
        candidate = result["candidate"]
        self.assertEqual(candidate, result["candidates"][0])
        self.assertEqual(candidate["fields"]["description"], "左轮实际速度")
        self.assertEqual(candidate["fields"]["unit"], "m/s")
        self.assertEqual(candidate["fields"]["range"], {"min": -5, "max": 5})
        self.assertEqual(candidate["fields"]["tags"], ["speed", "left"])
        self.assertGreater(candidate["confidence"], 0.0)
        self.assertLessEqual(candidate["confidence"], 1.0)
        self.assertIn("unit", candidate["field_confidence"])
        self.assertTrue(candidate["evidence"])
        self.assertTrue(any("未写入数据库" in text for text in result["warnings"]))
        self.assertTrue(any("manual" in text for text in result["warnings"]))
        # Current saved manual annotation is returned as read-only context.
        self.assertEqual(result["annotation"], self.saved["left"])
        self.assertEqual(result["annotation"]["provenance"], "manual")
        self.assertEqual(result["annotation"]["revision"], 1)
        self.assertEqual(result["variable"]["name"], "speed_left")
        self.assertEqual(result["var"]["name"], "speed_left")
        self.assertIs(result["ai_overwrite_protected"], True)
        self.assertIn("manual", result["hint"])
        self.assertEqual(result["annotation_semantics"], ANNOTATION_SEMANTICS)
        # Nothing at all was written: annotations, tags, revisions, state, idx unchanged.
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.annotations.get(BUILD_A, self.key("speed_left")),
                         self.saved["left"])
        self.assertEqual(self.revision_rows(), 5)
        self.assertEqual(self.annotation_rows(), 5)
        # Candidate is not discoverable via get/search.
        self.assertEqual(self.toolkit.call_tool("smartcar_search_annotations",
                                                {"query": "speed、left"})["total"], 0)

    def test_suggest_marks_imported_annotation_as_protected_and_keeps_it(self):
        right_key = self.key("speed_right")
        imported = self.annotations.upsert({
            "build_id": BUILD_A, "var_key": right_key,
            "display_name": "右轮速度（导入）", "tags": ["速度"],
            "provenance": "imported", "author": "import-file",
        })
        before = self.snapshot()
        result = self.toolkit.call_tool("smartcar_suggest_annotation", {
            "build_id": BUILD_A, "var_key": right_key, "source_text": SOURCE_RIGHT,
        })
        self.assertIs(result["persisted"], False)
        self.assertIs(result["ai_overwrite_protected"], True)
        self.assertEqual(result["annotation"]["provenance"], "imported")
        self.assertEqual(result["annotation"], imported)
        self.assertTrue(any("imported" in text for text in result["warnings"]))
        self.assertIn("imported", result["hint"])
        self.assertEqual(result["candidate"]["fields"]["unit"], "m/s")
        self.assertEqual(self.snapshot(), before)

    def test_suggest_on_unannotated_variable_creates_nothing(self):
        key = self.key("unannotated_temp")
        before = self.snapshot()
        result = self.toolkit.call_tool("smartcar_suggest_annotation", {
            "build_id": BUILD_A, "var_key": key, "source_text": SOURCE_TEMP,
        })
        self.assertIs(result["persisted"], False)
        self.assertIsNone(result["annotation"])
        self.assertIs(result["ai_overwrite_protected"], False)
        self.assertEqual(result["candidate"]["fields"]["description"], "板载温度读数")
        self.assertEqual(result["candidate"]["fields"]["unit"], "°C")
        self.assertEqual(result["candidate"]["fields"]["tags"], ["unannotated", "temp"])
        self.assertIn("persisted=false", result["hint"])
        self.assertEqual(self.snapshot(), before)
        self.assertFalse(self.annotations.get(BUILD_A, key))
        self.assertFalse(self.toolkit.call_tool("smartcar_get_annotation", {
            "build_id": BUILD_A, "var_key": key})["found"])
        self.assertEqual(self.toolkit.call_tool("smartcar_search_annotations", {
            "build_id": BUILD_A, "var_key": key})["total"], 0)
        self.assertEqual(self.annotation_rows(), 5)

    def test_suggest_rejects_attempts_to_save_or_choose_a_provider_via_arguments(self):
        before = self.snapshot()
        base = {"build_id": BUILD_A, "var_key": self.key("speed_left"),
                "source_text": SOURCE_LEFT}
        for extra in ({"save": True}, {"persisted": True}, {"provider": "evil"},
                      {"force": True}, {"source_file": "/etc/passwd"}):
            arguments = dict(base)
            arguments.update(extra)
            with self.subTest(extra=extra):
                with self.assertRaises(ToolError) as caught:
                    self.toolkit.call_tool("smartcar_suggest_annotation", arguments)
                self.assertEqual(caught.exception.code, "INVALID_ARGUMENT")
        self.assertEqual(self.snapshot(), before)

    def test_suggest_requires_indexed_variable(self):
        before = self.snapshot()
        with self.assertRaises(ToolError) as caught:
            self.suggest(var_key=UNKNOWN_KEY)
        self.assertEqual(caught.exception.code, "VARIABLE_NOT_FOUND")
        self.assertEqual(caught.exception.details["var_key"], UNKNOWN_KEY)
        # An annotation may exist without index metadata, but suggest refuses to guess.
        with self.assertRaises(ToolError) as caught:
            self.suggest(var_key=ORPHAN_KEY)
        self.assertEqual(caught.exception.code, "VARIABLE_NOT_FOUND")
        self.assertEqual(self.snapshot(), before)

    def test_suggest_invalid_source_text_and_keys(self):
        before = self.snapshot()
        cases = [
            {"build_id": BUILD_A, "var_key": self.key("speed_left")},  # missing source
            {"build_id": BUILD_A, "var_key": self.key("speed_left"), "source_text": 123},
            {"build_id": BUILD_A, "var_key": self.key("speed_left"), "source_text": None},
            {"build_id": BUILD_A, "var_key": self.key("speed_left"),
             "source_text": "x" * 500_001},
            {"build_id": "bad id", "var_key": self.key("speed_left"),
             "source_text": SOURCE_LEFT},
            {"build_id": BUILD_A, "var_key": "bad key", "source_text": SOURCE_LEFT},
            {"build_id": BUILD_A, "var_key": self.key("speed_left"), "source_text": "",
             "unexpected": 1},
        ]
        for arguments in cases:
            with self.subTest(arguments=str(arguments)[:120]):
                with self.assertRaises(ToolError) as caught:
                    self.toolkit.call_tool("smartcar_suggest_annotation", arguments)
                self.assertEqual(caught.exception.code, "INVALID_ARGUMENT")
        self.assertEqual(self.snapshot(), before)

    def test_suggest_custom_provider_is_injected_only_by_the_server(self):
        seen = []

        def provider(var, source_text):
            seen.append((dict(var), source_text))
            return {
                "fields": {"display_name": "左轮速度", "unit": "m/s"},
                "confidence": 0.5,
                "field_confidence": {"display_name": 0.5, "unit": 0.6},
                "evidence": ["fake adapter evidence"],
            }

        toolkit = AnnotationToolkit(self.annotations, suggest_provider=provider,
                                    clock=self.clock)
        before = self.snapshot()
        result = toolkit.call_tool("smartcar_suggest_annotation", {
            "build_id": BUILD_A, "var_key": self.key("speed_left"),
            "source_text": SOURCE_LEFT,
        })
        self.assertEqual(result["generator"], "provider")
        self.assertIs(result["persisted"], False)
        self.assertEqual(result["candidate"]["fields"],
                         {"display_name": "左轮速度", "unit": "m/s"})
        self.assertEqual(result["candidate"]["field_confidence"]["unit"], 0.6)
        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0][1], SOURCE_LEFT)
        self.assertEqual(seen[0][0]["name"], "speed_left")
        self.assertNotIn("build_id", seen[0][0])
        self.assertEqual(self.snapshot(), before)

    def test_suggest_provider_returning_multiple_candidates_and_failure_mapping(self):
        def multi(var, source_text):
            return [
                {"fields": {"unit": "m/s"}, "confidence": 0.2},
                {"fields": {"description": "第二个候选"}, "confidence": 0.9},
            ]

        toolkit = AnnotationToolkit(self.annotations, suggest_provider=multi,
                                    clock=self.clock)
        before = self.snapshot()
        result = toolkit.call_tool("smartcar_suggest_annotation", {
            "build_id": BUILD_A, "var_key": self.key("speed_left"),
            "source_text": SOURCE_LEFT,
        })
        self.assertEqual(len(result["candidates"]), 2)
        self.assertEqual(result["candidate"], result["candidates"][0])
        self.assertEqual(result["candidate"]["fields"], {"unit": "m/s"})
        self.assertIs(result["persisted"], False)
        self.assertEqual(self.snapshot(), before)

        def boom(var, source_text):
            raise RuntimeError("model unavailable")

        failing = AnnotationToolkit(self.annotations, suggest_provider=boom,
                                    clock=self.clock)
        with self.assertRaises(ToolError) as caught:
            failing.call_tool("smartcar_suggest_annotation", {
                "build_id": BUILD_A, "var_key": self.key("speed_left"),
                "source_text": SOURCE_LEFT,
            })
        self.assertEqual(caught.exception.code, "ANNOTATION_SUGGEST_FAILED")
        self.assertEqual(self.snapshot(), before)

        def invalid(var, source_text):
            return {"fields": {"provenance": "manual"}, "confidence": 0.9}

        invalid_toolkit = AnnotationToolkit(self.annotations, suggest_provider=invalid,
                                            clock=self.clock)
        with self.assertRaises(ToolError) as caught:
            invalid_toolkit.call_tool("smartcar_suggest_annotation", {
                "build_id": BUILD_A, "var_key": self.key("speed_left"),
                "source_text": SOURCE_LEFT,
            })
        self.assertEqual(caught.exception.code, "INVALID_ARGUMENT")
        self.assertEqual(self.snapshot(), before)


# ---------------------------------------------------------------------------
# Optional write tool: disabled by default
# ---------------------------------------------------------------------------


class WriteDisabledTests(AnnotationMcpTestCase):
    def test_write_tool_is_not_exposed_or_callable_by_default(self):
        self.assertFalse(self.toolkit.write_enabled)
        self.assertEqual(self.toolkit.tool_names, ANNOTATION_TOOL_NAMES)
        self.assertEqual([item["name"] for item in self.toolkit.tool_definitions()],
                         list(ANNOTATION_TOOL_NAMES))
        self.assertNotIn(ANNOTATION_WRITE_TOOL_NAME, self.handlers)
        self.assertEqual(set(self.handlers), set(ANNOTATION_TOOL_NAMES))
        before = self.snapshot()
        arguments = {
            "build_id": BUILD_A, "var_key": self.key("unannotated_temp"),
            "grant_id": "ann-grant-1", "expected_revision": 0,
            "fields": {"description": "尝试直接写入"}, "confidence": 0.5,
        }
        with self.assertRaises(ToolError) as caught:
            self.toolkit.call_tool(ANNOTATION_WRITE_TOOL_NAME, arguments)
        self.assertEqual(caught.exception.code, "ANNOTATION_WRITE_NOT_ENABLED")
        self.assertIn("默认关闭", caught.exception.message)
        # Calling the handler directly is rejected too.
        with self.assertRaises(ToolError) as caught:
            self.toolkit.annotate_variable(**arguments)
        self.assertEqual(caught.exception.code, "ANNOTATION_WRITE_NOT_ENABLED")
        self.assertEqual(self.snapshot(), before)
        self.assertFalse(self.annotations.get(BUILD_A, self.key("unannotated_temp")))
        # Read tools still work and a genuinely unknown name raises KeyError.
        self.assertEqual(self.toolkit.call_tool("smartcar_search_annotations", {})["total"], 5)
        with self.assertRaises(KeyError):
            self.toolkit.call_tool("smartcar_not_a_real_tool", {})
        # Building/using the standalone read-only toolkit does not mutate the
        # existing MCP tool table; registration is the lead's later step.
        self.assertEqual(tuple(MCP_TOOL_NAMES), self.mcp_tool_names_before)


# ---------------------------------------------------------------------------
# Optional write tool: explicit human grant
# ---------------------------------------------------------------------------


class WriteGrantTests(AnnotationMcpTestCase):
    def temp_write_args(self, **overrides):
        arguments = {
            "build_id": BUILD_A,
            "var_key": self.key("unannotated_temp"),
            "grant_id": "ann-grant-1",
            "expected_revision": 0,
            "fields": {"display_name": "板载温度", "description": "板载温度传感器读数",
                       "unit": "°C", "tags": ["温度", "板载"]},
            "confidence": 0.6,
        }
        arguments.update(overrides)
        return arguments

    def test_authorized_create_update_quota_and_revision_log(self):
        path = self.write_grant(var_keys=[self.key("unannotated_temp")], max_writes=2)
        toolkit = self.write_toolkit(path)
        self.assertTrue(toolkit.write_enabled)
        self.assertEqual(toolkit.tool_names, ALL_ANNOTATION_TOOL_NAMES)
        self.assertEqual([item["name"] for item in toolkit.tool_definitions()],
                         list(ALL_ANNOTATION_TOOL_NAMES))
        self.assertIn(ANNOTATION_WRITE_TOOL_NAME, build_annotation_handlers(toolkit))
        before = self.snapshot()

        created = toolkit.call_tool(ANNOTATION_WRITE_TOOL_NAME, self.temp_write_args())
        self.assertTrue(created["ok"])
        self.assertIs(created["persisted"], True)
        saved = created["annotation"]
        self.assertEqual(saved["build_id"], BUILD_A)
        self.assertEqual(saved["var_key"], self.key("unannotated_temp"))
        self.assertEqual(saved["display_name"], "板载温度")
        self.assertEqual(saved["description"], "板载温度传感器读数")
        self.assertEqual(saved["unit"], "°C")
        self.assertEqual(saved["tags"], ["温度", "板载"])
        self.assertEqual(saved["provenance"], "code-ai")
        self.assertEqual(saved["confidence"], 0.6)
        self.assertEqual(saved["author"], "alice")
        self.assertEqual(saved["revision"], 1)
        self.assertEqual(created["variable"]["name"], "unannotated_temp")
        self.assertEqual(created["grant"], {
            "grant_id": "ann-grant-1", "operator": "alice", "max_writes": 2,
            "used_writes": 1, "remaining_writes": 1,
            "expires_at_ms": 2_000_000_000_000,
        })
        self.assertEqual(created["annotation_semantics"], ANNOTATION_SEMANTICS)
        self.assertIn("未覆盖 manual/imported", created["notice"])
        self.assertEqual(self.annotations.get(BUILD_A, self.key("unannotated_temp")), saved)
        history = self.annotations.revisions(BUILD_A, self.key("unannotated_temp"))
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0]["action"], "create")
        self.assertEqual(history[0]["actor"], "alice")
        self.assertEqual(history[0]["snapshot"], saved)
        # The annotation is now searchable with tags and its read-only variable metadata.
        found = toolkit.call_tool("smartcar_search_annotations", {"tag": "温度"})
        self.assertEqual(found["total"], 1)
        self.assertEqual(found["items"][0]["annotation"], saved)
        self.assertEqual(found["items"][0]["variable"]["name"], "unannotated_temp")
        self.assertEqual(toolkit.call_tool("smartcar_search_annotations",
                                           {"provenance": "code-ai"})["total"], 2)
        # idx / state were not touched by the annotation write.
        mid = self.snapshot()
        self.assertEqual(mid["idx"], before["idx"])
        self.assertEqual(mid["state"], before["state"])
        self.assertEqual(self.store.get("keep"), {"hello": "world"})
        self.assertEqual(self.annotation_rows(), 6)

        # Existing code-ai rows may be updated with the current expected_revision.
        self.clock.advance(5)
        updated = toolkit.call_tool(ANNOTATION_WRITE_TOOL_NAME, self.temp_write_args(
            expected_revision=1,
            fields={"description": "板载温度（更新）"},
            confidence=0.7,
        ))
        self.assertIs(updated["persisted"], True)
        second = updated["annotation"]
        self.assertEqual(second["revision"], 2)
        self.assertEqual(second["display_name"], "板载温度")       # untouched field kept
        self.assertEqual(second["description"], "板载温度（更新）")
        self.assertEqual(second["unit"], "°C")
        self.assertEqual(second["tags"], ["温度", "板载"])
        self.assertEqual(second["provenance"], "code-ai")
        self.assertEqual(second["confidence"], 0.7)
        self.assertEqual(second["author"], "alice")
        self.assertEqual(updated["grant"]["used_writes"], 2)
        self.assertEqual(updated["grant"]["remaining_writes"], 0)
        history = self.annotations.revisions(BUILD_A, self.key("unannotated_temp"))
        self.assertEqual([entry["action"] for entry in history], ["update", "create"])
        self.assertEqual(history[0]["actor"], "alice")
        self.assertEqual(history[0]["snapshot"]["revision"], 2)

        # Quota is enforced: a third attempt is refused before any write.
        before_third = self.snapshot()
        with self.assertRaises(ToolError) as caught:
            toolkit.call_tool(ANNOTATION_WRITE_TOOL_NAME,
                              self.temp_write_args(expected_revision=2))
        self.assertEqual(caught.exception.code, "ANNOTATION_WRITE_DENIED")
        self.assertEqual(caught.exception.details["reason"], "quota_exhausted")
        self.assertEqual(self.snapshot(), before_third)
        self.assertEqual(self.annotations.get(BUILD_A, self.key("unannotated_temp")), second)

    def test_write_grant_mismatch_and_unavailable_reasons(self):
        path = self.write_grant(var_keys=[self.key("unannotated_temp")])
        toolkit = self.write_toolkit(path)
        before = self.snapshot()

        def denied(arguments, reason):
            with self.subTest(reason=reason):
                with self.assertRaises(ToolError) as caught:
                    toolkit.call_tool(ANNOTATION_WRITE_TOOL_NAME, self.temp_write_args(**arguments))
                self.assertEqual(caught.exception.code, "ANNOTATION_WRITE_DENIED")
                self.assertEqual(caught.exception.details["reason"], reason)
                self.assertEqual(self.snapshot(), before)

        denied({"grant_id": "other-grant"}, "grant_not_found")
        denied({"build_id": BUILD_B, "var_key": self.b_keys["unannotated_temp"]},
               "build_mismatch")
        denied({"var_key": self.key("speed_right")}, "var_not_allowed")

        # Unknown fields in the human grant invalidate it (fail closed).
        self.write_grant(force=True)
        denied({}, "invalid_grant")
        # A revoked grant is refused immediately; the file is re-read on each call.
        self.write_grant(revoked=True)
        denied({}, "revoked")
        # Expiry uses the injected clock; now >= expires_at is expired.
        self.write_grant(expires_at=self.clock.value)
        denied({}, "expired")
        self.write_grant(expires_at=self.clock.value + 1000)
        self.clock.advance(1000)
        denied({}, "expired")
        # Missing / malformed file: fail closed with a stable reason.
        missing = self.temp_path / "no-such-grant.json"
        missing_toolkit = self.write_toolkit(missing)
        with self.assertRaises(ToolError) as caught:
            missing_toolkit.call_tool(ANNOTATION_WRITE_TOOL_NAME, self.temp_write_args())
        self.assertEqual(caught.exception.code, "ANNOTATION_WRITE_DENIED")
        self.assertEqual(caught.exception.details["reason"], "grant_unavailable")
        malformed = self.temp_path / "malformed.json"
        malformed.write_text("{not valid json", encoding="utf-8")
        malformed_toolkit = self.write_toolkit(malformed)
        with self.assertRaises(ToolError) as caught:
            malformed_toolkit.call_tool(ANNOTATION_WRITE_TOOL_NAME, self.temp_write_args())
        self.assertEqual(caught.exception.code, "ANNOTATION_WRITE_DENIED")
        self.assertEqual(caught.exception.details["reason"], "invalid_grant")
        self.assertEqual(self.snapshot(), before)

    def test_write_never_overwrites_manual_or_imported_and_has_no_force(self):
        left_key = self.key("speed_left")
        right_key = self.key("speed_right")
        imported = self.annotations.upsert({
            "build_id": BUILD_A, "var_key": right_key,
            "display_name": "右轮速度（导入）", "tags": ["速度"],
            "provenance": "imported", "author": "import-file",
        })
        path = self.write_grant(
            var_keys=[left_key, right_key, self.key("unannotated_temp")], max_writes=3)
        toolkit = self.write_toolkit(path)
        before = self.snapshot()

        manual_args = self.temp_write_args(
            var_key=left_key, expected_revision=1,
            fields={"description": "AI 覆盖人工"}, confidence=0.9)
        with self.assertRaises(ToolError) as caught:
            toolkit.call_tool(ANNOTATION_WRITE_TOOL_NAME, manual_args)
        self.assertEqual(caught.exception.code, "PROVENANCE_PROTECTED")
        self.assertEqual(caught.exception.details["current_provenance"], "manual")
        self.assertEqual(caught.exception.details["existing"], self.saved["left"])
        self.assertEqual(self.snapshot(), before)

        imported_args = self.temp_write_args(
            var_key=right_key, expected_revision=1,
            fields={"description": "AI 覆盖导入"}, confidence=0.9)
        with self.assertRaises(ToolError) as caught:
            toolkit.call_tool(ANNOTATION_WRITE_TOOL_NAME, imported_args)
        self.assertEqual(caught.exception.code, "PROVENANCE_PROTECTED")
        self.assertEqual(caught.exception.details["current_provenance"], "imported")
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.annotations.get(BUILD_A, right_key), imported)

        # force is not part of the tool at all: even with a valid grant it is rejected.
        forced = self.temp_write_args(var_key=left_key, expected_revision=1, force=True)
        with self.assertRaises(ToolError) as caught:
            toolkit.call_tool(ANNOTATION_WRITE_TOOL_NAME, forced)
        self.assertEqual(caught.exception.code, "INVALID_ARGUMENT")
        # Direct handler calls do not accept force either (no **kwargs sink).
        with self.assertRaises(TypeError):
            toolkit.annotate_variable(**self.temp_write_args(
                var_key=left_key, expected_revision=1, force=True))
        # Caller cannot smuggle provenance/author/confidence through fields.
        for bad_fields in (
            {"description": "x", "provenance": "manual"},
            {"description": "x", "author": "attacker"},
            {"description": "x", "confidence": 0.99},
        ):
            with self.subTest(bad_fields=bad_fields):
                with self.assertRaises(ToolError) as caught:
                    toolkit.call_tool(ANNOTATION_WRITE_TOOL_NAME, self.temp_write_args(
                        var_key=left_key, expected_revision=1, fields=bad_fields))
                self.assertEqual(caught.exception.code, "INVALID_ARGUMENT")
        with self.assertRaises(ToolError) as caught:
            toolkit.call_tool(ANNOTATION_WRITE_TOOL_NAME, self.temp_write_args(
                var_key=left_key, expected_revision=1, provenance="manual"))
        self.assertEqual(caught.exception.code, "INVALID_ARGUMENT")
        self.assertEqual(self.snapshot(), before)

        # Rejected manual/imported attempts did not consume the grant: 3 attempts remain,
        # so the first successful write on the unannotated variable reports 2 remaining.
        created = toolkit.call_tool(ANNOTATION_WRITE_TOOL_NAME, self.temp_write_args())
        self.assertEqual(created["grant"]["used_writes"], 1)
        self.assertEqual(created["grant"]["remaining_writes"], 2)
        self.assertEqual(self.annotations.get(BUILD_A, left_key), self.saved["left"])
        self.assertEqual(self.annotations.get(BUILD_A, right_key), imported)

    def test_write_revision_lock_and_invalid_expected_revision(self):
        path = self.write_grant(var_keys=[self.key("unannotated_temp")], max_writes=2)
        toolkit = self.write_toolkit(path)
        before = self.snapshot()

        # New annotation requires expected_revision=0.
        with self.assertRaises(ToolError) as caught:
            toolkit.call_tool(ANNOTATION_WRITE_TOOL_NAME,
                              self.temp_write_args(expected_revision=1))
        self.assertEqual(caught.exception.code, "REVISION_MISMATCH")
        self.assertEqual(caught.exception.details["current_revision"], 0)
        self.assertEqual(caught.exception.details["expected_revision"], 1)
        self.assertIsNone(caught.exception.details["existing"])
        self.assertEqual(self.snapshot(), before)

        created = toolkit.call_tool(ANNOTATION_WRITE_TOOL_NAME, self.temp_write_args())
        self.assertEqual(created["annotation"]["revision"], 1)
        self.assertEqual(created["grant"]["remaining_writes"], 1)
        after_create = self.snapshot()

        # Stale revision on an existing code-ai row is refused and does not consume quota.
        with self.assertRaises(ToolError) as caught:
            toolkit.call_tool(ANNOTATION_WRITE_TOOL_NAME,
                              self.temp_write_args(expected_revision=0))
        self.assertEqual(caught.exception.code, "REVISION_MISMATCH")
        self.assertEqual(caught.exception.details["current_revision"], 1)
        self.assertEqual(caught.exception.details["existing"]["revision"], 1)
        self.assertEqual(self.snapshot(), after_create)

        # Still one attempt left, so a matching update succeeds and exhausts the grant.
        updated = toolkit.call_tool(ANNOTATION_WRITE_TOOL_NAME, self.temp_write_args(
            expected_revision=1, fields={"display_name": "板载温度（改名）"}))
        self.assertEqual(updated["annotation"]["revision"], 2)
        self.assertEqual(updated["annotation"]["display_name"], "板载温度（改名）")
        self.assertEqual(updated["grant"]["remaining_writes"], 0)
        with self.assertRaises(ToolError) as caught:
            toolkit.call_tool(ANNOTATION_WRITE_TOOL_NAME,
                              self.temp_write_args(expected_revision=2))
        self.assertEqual(caught.exception.code, "ANNOTATION_WRITE_DENIED")
        self.assertEqual(caught.exception.details["reason"], "quota_exhausted")
        self.assertEqual(self.annotations.revisions(BUILD_A, self.key("unannotated_temp"))[0]
                         ["snapshot"]["revision"], 2)

        # Invalid/missing expected_revision is an argument error, never treated as 0.
        before_bad = self.snapshot()
        for bad in (None, True, -1, 1.0, "0"):
            with self.subTest(expected_revision=bad):
                with self.assertRaises(ToolError) as caught:
                    toolkit.call_tool(ANNOTATION_WRITE_TOOL_NAME,
                                      self.temp_write_args(expected_revision=bad))
                self.assertEqual(caught.exception.code, "INVALID_ARGUMENT")
        args = self.temp_write_args()
        del args["expected_revision"]
        with self.assertRaises(ToolError) as caught:
            toolkit.call_tool(ANNOTATION_WRITE_TOOL_NAME, args)
        self.assertEqual(caught.exception.code, "INVALID_ARGUMENT")
        self.assertEqual(self.snapshot(), before_bad)

    def test_write_grant_is_reread_revocation_and_new_grant_operator(self):
        path = self.write_grant(grant_id="grant-one", operator="alice",
                                var_keys=[self.key("unannotated_temp")], max_writes=2)
        toolkit = self.write_toolkit(path)
        created = toolkit.call_tool(ANNOTATION_WRITE_TOOL_NAME, self.temp_write_args(
            grant_id="grant-one"))
        self.assertEqual(created["annotation"]["author"], "alice")
        self.assertEqual(created["grant"]["remaining_writes"], 1)

        # Human revokes the grant by editing the file; the very next call is denied.
        self.write_grant(grant_id="grant-one", operator="alice",
                         var_keys=[self.key("unannotated_temp")], max_writes=2,
                         revoked=True)
        before = self.snapshot()
        with self.assertRaises(ToolError) as caught:
            toolkit.call_tool(ANNOTATION_WRITE_TOOL_NAME, self.temp_write_args(
                grant_id="grant-one", expected_revision=1,
                fields={"description": "撤销后的更新"}))
        self.assertEqual(caught.exception.code, "ANNOTATION_WRITE_DENIED")
        self.assertEqual(caught.exception.details["reason"], "revoked")
        self.assertEqual(self.snapshot(), before)

        # A new human grant (new grant_id/operator) is picked up without restarting.
        self.write_grant(grant_id="grant-two", operator="bob", max_writes=1,
                         var_keys=[self.key("unannotated_temp")])
        updated = toolkit.call_tool(ANNOTATION_WRITE_TOOL_NAME, self.temp_write_args(
            grant_id="grant-two", expected_revision=1,
            fields={"description": "由 bob 授权更新"}))
        self.assertEqual(updated["annotation"]["revision"], 2)
        self.assertEqual(updated["annotation"]["author"], "bob")
        self.assertEqual(updated["annotation"]["provenance"], "code-ai")
        self.assertEqual(updated["grant"]["grant_id"], "grant-two")
        self.assertEqual(updated["grant"]["operator"], "bob")
        self.assertEqual(updated["grant"]["remaining_writes"], 0)
        history = self.annotations.revisions(BUILD_A, self.key("unannotated_temp"))
        self.assertEqual(history[0]["action"], "update")
        self.assertEqual(history[0]["actor"], "bob")
        self.assertEqual(history[0]["snapshot"]["author"], "bob")

    def test_write_requires_indexed_variable_and_valid_fields(self):
        path = self.write_grant(
            var_keys=[UNKNOWN_KEY, self.key("unannotated_temp")], max_writes=1)
        toolkit = self.write_toolkit(path)
        before = self.snapshot()
        with self.assertRaises(ToolError) as caught:
            toolkit.call_tool(ANNOTATION_WRITE_TOOL_NAME, self.temp_write_args(
                var_key=UNKNOWN_KEY))
        self.assertEqual(caught.exception.code, "VARIABLE_NOT_FOUND")
        self.assertEqual(caught.exception.details["var_key"], UNKNOWN_KEY)
        self.assertEqual(self.snapshot(), before)
        # The refused variable check did not consume the single available attempt.
        created = toolkit.call_tool(ANNOTATION_WRITE_TOOL_NAME, self.temp_write_args())
        self.assertEqual(created["grant"]["remaining_writes"], 0)

        # Argument/field validation never persists.  Use speed_right (still unannotated
        # in this test) so a valid revision expectation is in force and the data layer's
        # own field validation is what rejects range/tags/unit.
        right_key = self.key("speed_right")
        toolkit2 = self.write_toolkit(self.write_grant(
            name="grant2.json", var_keys=[right_key], max_writes=3))
        before = self.snapshot()
        base = self.temp_write_args(var_key=right_key)

        def bad(**overrides):
            arguments = dict(base)
            arguments.update(overrides)
            return arguments

        bad_calls = [
            bad(fields=[]),
            bad(fields={}),
            bad(fields="description"),
            bad(confidence=1.5),
            bad(confidence=-0.1),
            bad(confidence=True),
            bad(confidence="0.5"),
            bad(fields={"tags": "not-an-array"}),
            bad(fields={"range": {"min": 5, "max": -5}}),
            bad(fields={"unit": "m/s\nbad"}),
            bad(grant_id=""),
        ]
        for arguments in bad_calls:
            with self.subTest(arguments=str(arguments)[:140]):
                with self.assertRaises(ToolError) as caught:
                    toolkit2.call_tool(ANNOTATION_WRITE_TOOL_NAME, arguments)
                self.assertEqual(caught.exception.code, "INVALID_ARGUMENT")
        self.assertEqual(self.snapshot(), before)
        self.assertFalse(self.annotations.get(BUILD_A, right_key))

    def test_write_attempt_quota_is_consumed_even_if_data_layer_rejects(self):
        # Documented fail-closed accounting: an authorized attempt that reaches upsert
        # consumes quota even when field validation rejects it, preventing retry loops.
        path = self.write_grant(var_keys=[self.key("unannotated_temp")], max_writes=1)
        toolkit = self.write_toolkit(path)
        before = self.snapshot()
        with self.assertRaises(ToolError) as caught:
            toolkit.call_tool(ANNOTATION_WRITE_TOOL_NAME, self.temp_write_args(
                fields={"unit": "m/s\nbad"}))
        self.assertEqual(caught.exception.code, "INVALID_ARGUMENT")
        self.assertEqual(self.snapshot(), before)
        with self.assertRaises(ToolError) as caught:
            toolkit.call_tool(ANNOTATION_WRITE_TOOL_NAME, self.temp_write_args())
        self.assertEqual(caught.exception.code, "ANNOTATION_WRITE_DENIED")
        self.assertEqual(caught.exception.details["reason"], "quota_exhausted")
        self.assertEqual(self.snapshot(), before)


# ---------------------------------------------------------------------------
# Grant document validation (pure, no Store)
# ---------------------------------------------------------------------------


class GrantDocumentTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.temp_path = Path(temporary.name)

    def write_document(self, document, name="grant.json"):
        path = self.temp_path / name
        if isinstance(document, str):
            path.write_text(document, encoding="utf-8")
        else:
            path.write_text(json.dumps(document, ensure_ascii=False), encoding="utf-8")
        return path

    def test_validate_and_load_accepted_formats(self):
        normalized = validate_annotation_grant(grant_document())
        self.assertEqual(normalized["version"], 1)
        self.assertEqual(normalized["grant_id"], "ann-grant-1")
        self.assertEqual(normalized["operator"], "alice")
        self.assertEqual(normalized["build_id"], BUILD_A)
        self.assertEqual(normalized["var_keys"], ["var-1"])
        self.assertEqual(normalized["max_writes"], 2)
        self.assertEqual(normalized["expires_at_ms"], 2_000_000_000_000)
        self.assertIs(normalized["revoked"], False)
        self.assertEqual(normalized["note"], "unit-test human grant")

        single = load_annotation_grants(self.write_document(grant_document(), "single.json"))
        self.assertTrue(single["configured"])
        self.assertTrue(single["exists"])
        self.assertEqual(single["errors"], [])
        self.assertEqual(len(single["grants"]), 1)
        array = load_annotation_grants(self.write_document(
            [grant_document(grant_id="g1"), grant_document(grant_id="g2")], "array.json"))
        self.assertEqual([grant["grant_id"] for grant in array["grants"]], ["g1", "g2"])
        wrapped = load_annotation_grants(self.write_document(
            {"grants": [grant_document(grant_id="g3")]}, "wrapped.json"))
        self.assertEqual([grant["grant_id"] for grant in wrapped["grants"]], ["g3"])
        self.assertEqual(wrapped["errors"], [])

        # ISO 8601 with an explicit timezone is accepted and normalized to ms.
        iso = load_annotation_grants(self.write_document(grant_document(
            expires_at="2033-05-18T11:33:20+08:00"), "iso.json"))
        self.assertEqual(iso["grants"][0]["expires_at_ms"], 2_000_000_000_000)
        iso_z = load_annotation_grants(self.write_document(grant_document(
            expires_at="2033-05-18T03:33:20Z"), "iso-z.json"))
        self.assertEqual(iso_z["grants"][0]["expires_at_ms"], 2_000_000_000_000)
        # created_at is informational and accepted as string or number.
        with_created = load_annotation_grants(self.write_document(grant_document(
            created_at="2033-01-01T00:00:00+08:00"), "created.json"))
        self.assertEqual(with_created["errors"], [])
        self.assertEqual(len(with_created["grants"]), 1)

    def test_invalid_grants_fail_closed(self):
        cases = [
            ("not-object", ["not", "an", "object"]),
            ("unknown-field", grant_document(force=True)),
            ("bad-version", grant_document(version=2)),
            ("bad-grant-id", grant_document(grant_id="-starts-with-dash")),
            ("blank-grant-id", grant_document(grant_id="  ")),
            ("missing-operator", {key: value for key, value in grant_document().items()
                                  if key != "operator"}),
            ("multi-line-operator", grant_document(operator="alice\nbob")),
            ("blank-build", grant_document(build_id="")),
            ("build-with-space", grant_document(build_id="bad build")),
            ("empty-var-keys", grant_document(var_keys=[])),
            ("var-keys-not-list", grant_document(var_keys="var-1")),
            ("duplicate-var-keys", grant_document(var_keys=["var-1", "var-1"])),
            ("bad-var-key", grant_document(var_keys=["bad key"])),
            ("bool-var-key", grant_document(var_keys=[True])),
            ("missing-expiry", {key: value for key, value in grant_document().items()
                                if key != "expires_at"}),
            ("naive-iso", grant_document(expires_at="2033-05-18T03:33:20")),
            ("bad-expiry", grant_document(expires_at="tomorrow")),
            ("zero-expiry", grant_document(expires_at=0)),
            ("max-writes-zero", grant_document(max_writes=0)),
            ("max-writes-too-big", grant_document(max_writes=1001)),
            ("max-writes-bool", grant_document(max_writes=True)),
            ("revoked-string", grant_document(revoked="yes")),
            ("note-too-long", grant_document(note="x" * 2001)),
        ]
        for label, document in cases:
            with self.subTest(label=label):
                with self.assertRaises(AnnotationGrantError):
                    validate_annotation_grant(document)
        for label, document in cases:
            if label == "not-object":
                continue  # a bare array is a valid multi-grant document
            with self.subTest(load_label=label):
                loaded = load_annotation_grants(self.write_document(document, f"{label}.json"))
                self.assertEqual(loaded["grants"], [])
                self.assertTrue(loaded["errors"])
                self.assertEqual(loaded["errors"][0]["code"], "INVALID_GRANT")
                with self.assertRaises(AnnotationGrantError):
                    validate_annotation_grant(document)

    def test_duplicate_grant_ids_are_rejected_fail_closed(self):
        path = self.write_document(
            {"grants": [grant_document(grant_id="dup"), grant_document(grant_id="dup"),
                        grant_document(grant_id="unique")]},
            "duplicate.json")
        loaded = load_annotation_grants(path)
        self.assertEqual([grant["grant_id"] for grant in loaded["grants"]], ["unique"])
        self.assertTrue(any("重复的 grant_id" in item["message"]
                            for item in loaded["errors"]))

    def test_missing_empty_and_malformed_grant_files(self):
        self.assertEqual(load_annotation_grants(None)["configured"], False)
        self.assertEqual(load_annotation_grants(None)["grants"], [])
        missing = load_annotation_grants(self.temp_path / "missing.json")
        self.assertTrue(missing["configured"])
        self.assertFalse(missing["exists"])
        self.assertEqual(missing["grants"], [])
        self.assertEqual(missing["errors"][0]["code"], "GRANT_UNAVAILABLE")
        malformed_path = self.write_document("{not json", "bad.json")
        malformed = load_annotation_grants(malformed_path)
        self.assertTrue(malformed["exists"])
        self.assertEqual(malformed["grants"], [])
        self.assertEqual(malformed["errors"][0]["code"], "INVALID_GRANT")
        empty = load_annotation_grants(self.write_document({"grants": []}, "empty.json"))
        self.assertEqual(empty["grants"], [])
        self.assertEqual(empty["errors"][0]["code"], "INVALID_GRANT")

    def test_loader_reads_but_never_changes_the_grant_file(self):
        path = self.write_document(grant_document())
        raw = path.read_bytes()
        load_annotation_grants(path)
        load_annotation_grants(path)
        self.assertEqual(path.read_bytes(), raw)


# ---------------------------------------------------------------------------
# Handoff / integration surface
# ---------------------------------------------------------------------------


class HandoffSurfaceTests(AnnotationMcpTestCase):
    def test_build_handlers_does_not_touch_mcp_tools_or_store(self):
        snapshot = self.snapshot()
        handlers = build_annotation_handlers(self.annotations, clock=self.clock)
        self.assertEqual(set(handlers), set(ANNOTATION_TOOL_NAMES))
        for name, handler in handlers.items():
            self.assertTrue(callable(handler), name)
        self.assertEqual(handlers["smartcar_search_annotations"](
            build_id=BUILD_A)["total"], 4)
        self.assertEqual(handlers["smartcar_get_annotation"](
            build_id=BUILD_A, var_key=self.key("speed_left"))["annotation"],
            self.saved["left"])
        self.assertIs(handlers["smartcar_suggest_annotation"](
            build_id=BUILD_A, var_key=self.key("speed_left"),
            source_text=SOURCE_LEFT)["persisted"], False)
        self.assertEqual(self.snapshot(), snapshot)
        # Building handlers does not mutate the existing MCP tool table; registration
        # (merging definitions into tools/list and dispatch) is the lead's later step.
        self.assertEqual(tuple(MCP_TOOL_NAMES), self.mcp_tool_names_before)

    def test_build_handlers_with_write_grant_includes_gated_tool(self):
        path = self.write_grant(var_keys=[self.key("unannotated_temp")], max_writes=1)
        handlers = build_annotation_handlers(self.annotations, annotate_auth_path=str(path),
                                             clock=self.clock)
        self.assertEqual(set(handlers), set(ALL_ANNOTATION_TOOL_NAMES))
        result = handlers[ANNOTATION_WRITE_TOOL_NAME](
            build_id=BUILD_A, var_key=self.key("unannotated_temp"), grant_id="ann-grant-1",
            expected_revision=0, fields={"description": "通过注入 handler 写入"},
            confidence=0.4)
        self.assertIs(result["persisted"], True)
        self.assertEqual(result["annotation"]["provenance"], "code-ai")
        self.assertEqual(result["annotation"]["author"], "alice")
        # Passing an existing toolkit plus constructor kwargs is rejected.
        with self.assertRaises(TypeError):
            build_annotation_handlers(self.toolkit, clock=self.clock)
        # A toolkit constructed without write authorization exposes only read tools.
        self.assertEqual(set(build_annotation_handlers(self.annotations)),
                         set(ANNOTATION_TOOL_NAMES))

    def test_constructor_validates_injection_inputs(self):
        with self.assertRaises(TypeError):
            AnnotationToolkit(object())
        with self.assertRaises(TypeError):
            AnnotationToolkit(self.annotations, suggest_provider="not-callable")
        with self.assertRaises(TypeError):
            AnnotationToolkit(self.annotations, clock="not-callable")
        with self.assertRaises(TypeError):
            AnnotationToolkit(self.annotations, annotate_auth_path=123)

        class ReadOnlyFake:
            def search(self, *args, **kwargs):
                return {}

            def get(self, *args, **kwargs):
                return None

            def suggest_from_source(self, *args, **kwargs):
                return {}

        # Read-only duck typing is enough when the write tool is not enabled.
        toolkit = AnnotationToolkit(ReadOnlyFake())
        self.assertFalse(toolkit.write_enabled)
        with self.assertRaises(TypeError):
            AnnotationToolkit(ReadOnlyFake(), annotate_auth_path=self.temp_path / "x.json")


if __name__ == "__main__":
    unittest.main()
