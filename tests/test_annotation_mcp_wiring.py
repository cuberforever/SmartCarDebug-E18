"""Wiring tests: annotation tools served by the real MCP stdio server.

Only temporary ``Store`` files, a stub gateway client for the legacy tools and
the actual ``smartcar_debug.mcp_server`` in-process/subprocess transport are
used.  No serial port, real board, MCU LOG, network request, MCP SDK or external
model is involved.

Covered here:

* ``McpStdioServer`` ``tools/list`` merges the three read-only annotation tools
  into the 16 legacy gateway tools and never registers the write prototype;
* ``tools/call`` dispatches search / get / suggest through the shared
  ``VariableAnnotations`` instance; suggest returns ``persisted: false`` and
  leaves every SQLite table untouched;
* validation failures and ``ToolError`` become ``isError: true`` tool results,
  while unknown tools / write tool attempts remain JSON-RPC ``-32602``;
* ``build_annotation_toolkit`` runs once in ``main`` with ``--data-dir`` and the
  real ``python -m smartcar_debug.mcp_server`` subprocess reads that data dir.
"""

from __future__ import annotations

import gc
import hashlib
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "gateway") not in sys.path:
    sys.path.insert(0, str(ROOT / "gateway"))

from smartcar_debug import mcp_server  # noqa: E402
from smartcar_debug.annotation_mcp import (  # noqa: E402
    ALL_ANNOTATION_TOOL_NAMES,
    ANNOTATION_SEMANTICS,
    ANNOTATION_TOOL_NAMES,
    ANNOTATION_WRITE_TOOL_NAME,
    AnnotationToolkit,
    annotation_tool_definitions,
)
from smartcar_debug.annotations import (  # noqa: E402
    REVISION_TABLE,
    TABLE,
    TAG_TABLE,
    VariableAnnotations,
)
from smartcar_debug.index import digest  # noqa: E402
from smartcar_debug.mcp_server import (  # noqa: E402
    DEFAULT_ANNOTATION_DATA_DIR,
    McpStdioServer,
    build_annotation_toolkit,
    build_parser,
    close_annotation_toolkit,
    resolve_config,
)
from smartcar_debug.mcp_tools import (  # noqa: E402
    TOOL_NAMES,
    GatewayClient,
    GatewayHttpError,
    McpToolkit,
)
from smartcar_debug.store import Store  # noqa: E402


BUILD_A = "a" * 32
UNKNOWN_KEY = "9" * 32
META_TABLE = "variable_annotation_meta"

# name, project-relative file, type_name, encoding
SPECS = (
    ("speed_left", "control/speed_control.c", "float", "float"),
    ("speed_right", "control/speed_control.c", "float", "float"),
    ("battery_voltage", "sensor/battery.c", "float", "float"),
    ("unannotated_temp", "sensor/temp.c", "float", "float"),
)

SOURCE_LEFT = "// 左轮实际速度，单位: m/s，范围: -5 ~ 5\nfloat speed_left = 0.0f;\n"
SOURCE_TEMP = "// 板载温度读数，单位: °C\nfloat unannotated_temp = 0.0f;\n"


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


def seed_annotations(annotations, keys):
    """Two saved annotations: one manual, one code-ai; others stay unannotated."""

    left = annotations.upsert({
        "build_id": BUILD_A, "var_key": keys["speed_left"],
        "display_name": "左轮实际速度",
        "description": "左侧编码器测量的实际轮速，前进为正",
        "unit": "m/s", "range": {"min": -5, "max": 5},
        "tags": ["速度", "左轮", "编码器"],
        "provenance": "manual", "author": "tester",
    })
    battery = annotations.upsert({
        "build_id": BUILD_A, "var_key": keys["battery_voltage"],
        "display_name": "电池电压", "description": "电池端电压采样",
        "unit": "V", "tags": ["Power", "电源"],
        "provenance": "code-ai", "confidence": 0.8, "author": "heuristic-v1",
    })
    return {"left": left, "battery": battery}


def table_rows(connection, name):
    return connection.execute(f"SELECT rowid, * FROM {name} ORDER BY rowid").fetchall()


def database_snapshot(store):
    """Exact contents of every table the annotation tools read or may touch."""

    return {
        "annotations": table_rows(store.db, TABLE),
        "tags": table_rows(store.db, TAG_TABLE),
        "revisions": table_rows(store.db, REVISION_TABLE),
        "meta": table_rows(store.db, META_TABLE),
        "state": table_rows(store.db, "state"),
        "idx": table_rows(store.db, "idx"),
    }


class _StubGatewayClient(GatewayClient):
    """Legacy-tool gateway double; annotation tools must never call it."""

    def __init__(self):
        self.calls: list[tuple[str, str]] = []
        self.health = {
            "service": "smartcar-debug", "api_version": 1, "version": "0.4.3",
            "mode": "host", "instance_id": "stub", "demo": True,
            "capabilities": ["mock"],
        }

    def request(self, method, route, *, params=None, body=None):
        self.calls.append((method, route))
        if method == "GET" and route == "/api/v1/health":
            return json.loads(json.dumps(self.health))
        raise GatewayHttpError(404, method, route, detail="Not Found",
                               payload={"detail": "Not Found"})


def call_tool(server, name, arguments):
    return server.handle_message({
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": name, "arguments": arguments},
    })


class _WiringCase(unittest.TestCase):
    """Temporary gateway data dir with one index, two annotations and the server."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="smartcar-annotation-wiring-")
        self.addCleanup(temporary.cleanup)
        self.temp_path = Path(temporary.name)
        self.data_dir = self.temp_path / "host"
        self.store = Store(self.data_dir)
        self.addCleanup(self._close_fixture)
        self.store.insert(make_index(BUILD_A), source="tests")
        self.store.put("keep", {"hello": "world"})
        self.annotations = VariableAnnotations(self.store)
        self.keys = {name: variable_key(BUILD_A, name) for name, *_ in SPECS}
        self.seeded = seed_annotations(self.annotations, self.keys)
        self._servers: list[McpStdioServer] = []

    def _close_fixture(self):
        for server in getattr(self, "_servers", []):
            close_annotation_toolkit(getattr(server, "annotation_toolkit", None))
        try:
            self.annotations.close()
        except Exception:  # noqa: BLE001 - test cleanup
            pass
        try:
            self.store.db.close()
        except Exception:  # noqa: BLE001 - test cleanup
            pass
        gc.collect()

    def make_server(self, *, annotation_toolkit=None, build=True):
        client = _StubGatewayClient()
        toolkit = McpToolkit(client, client_id="annotation-wiring", audit_path=None)
        if build and annotation_toolkit is None:
            annotation_toolkit = build_annotation_toolkit({"data_dir": str(self.data_dir)})
        server = McpStdioServer(toolkit, annotation_toolkit=annotation_toolkit)
        self._servers.append(server)
        return client, toolkit, server

    # -- response helpers ---------------------------------------------------

    def listed_tools(self, server):
        response = server.handle_message({
            "jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {},
        })
        self.assertIn("result", response, response)
        return response["result"]["tools"]

    def ok_result(self, response):
        self.assertIn("result", response, response)
        result = response["result"]
        self.assertFalse(result["isError"], result)
        payload = result["structuredContent"]
        self.assertTrue(payload["ok"])
        self.assertEqual(json.loads(result["content"][0]["text"]), payload)
        self.assertEqual(result["content"][0]["type"], "text")
        return payload

    def error_result(self, response, code):
        self.assertIn("result", response, response)
        result = response["result"]
        self.assertTrue(result["isError"], result)
        payload = result["structuredContent"]
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["error"]["code"], code, payload["error"])
        self.assertEqual(json.loads(result["content"][0]["text"]), payload)
        return payload


class AnnotationWiringConfigTests(_WiringCase):
    def test_resolve_config_data_dir_default_env_and_cli(self):
        config = resolve_config(build_parser().parse_args([]), {})
        self.assertEqual(config["data_dir"], str(DEFAULT_ANNOTATION_DATA_DIR))
        self.assertEqual(Path(config["data_dir"]), Path.home() / ".smartcar-debug" / "host")
        self.assertEqual(config["base_url"], "http://127.0.0.1:8765")

        env = {"SMARTCAR_MCP_DATA_DIR": str(self.temp_path / "env-data")}
        config = resolve_config(build_parser().parse_args([]), env)
        self.assertEqual(config["data_dir"], str(self.temp_path / "env-data"))

        args = build_parser().parse_args(["--data-dir", str(self.temp_path / "cli-data")])
        config = resolve_config(args, env)
        self.assertEqual(config["data_dir"], str(self.temp_path / "cli-data"))

        # An explicit empty value falls back to the default Host data directory.
        config = resolve_config(build_parser().parse_args(["--data-dir", ""]), env)
        self.assertEqual(config["data_dir"], str(DEFAULT_ANNOTATION_DATA_DIR))

    def test_build_annotation_toolkit_uses_data_dir_and_is_read_only(self):
        annotation_toolkit = build_annotation_toolkit({"data_dir": str(self.data_dir)})
        self.addCleanup(close_annotation_toolkit, annotation_toolkit)
        self.assertIsInstance(annotation_toolkit, AnnotationToolkit)
        self.assertFalse(annotation_toolkit.write_enabled)
        self.assertEqual(annotation_toolkit.tool_names, ANNOTATION_TOOL_NAMES)
        self.assertNotIn(ANNOTATION_WRITE_TOOL_NAME, annotation_toolkit.tool_names)
        self.assertEqual([item["name"] for item in annotation_toolkit.tool_definitions()],
                         list(ANNOTATION_TOOL_NAMES))
        # The write prototype still exists in annotation_mcp, just not in the server.
        self.assertIn(ANNOTATION_WRITE_TOOL_NAME, ALL_ANNOTATION_TOOL_NAMES)
        # It reads the same SQLite database as the fixture gateway Store.
        found = annotation_toolkit.call_tool("smartcar_get_annotation", {
            "build_id": BUILD_A, "var_key": self.keys["speed_left"],
        })
        self.assertTrue(found["found"])
        self.assertEqual(found["annotation"]["display_name"], "左轮实际速度")
        unannotated = annotation_toolkit.call_tool("smartcar_get_annotation", {
            "build_id": BUILD_A, "var_key": self.keys["unannotated_temp"],
        })
        self.assertFalse(unannotated["found"])
        self.assertEqual(unannotated["variable"]["name"], "unannotated_temp")

    def test_main_builds_one_annotation_toolkit_for_the_whole_stdio_session(self):
        messages = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize",
             "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                        "clientInfo": {"name": "wiring-test", "version": "1"}}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
             "params": {"name": "smartcar_search_annotations",
                        "arguments": {"tag": "速度"}}},
            {"jsonrpc": "2.0", "id": 4, "method": "tools/call",
             "params": {"name": "smartcar_get_annotation",
                        "arguments": {"build_id": BUILD_A,
                                      "var_key": self.keys["battery_voltage"]}}},
            {"jsonrpc": "2.0", "id": 5, "method": "tools/call",
             "params": {"name": "smartcar_suggest_annotation",
                        "arguments": {"build_id": BUILD_A,
                                      "var_key": self.keys["unannotated_temp"],
                                      "source_text": SOURCE_TEMP}}},
        ]
        stdin = io.StringIO("\n".join(json.dumps(item, ensure_ascii=False)
                                      for item in messages) + "\n")
        stdout = io.StringIO()
        stderr = io.StringIO()
        built: list[AnnotationToolkit] = []
        captured: dict = {}
        real_build = mcp_server.build_annotation_toolkit
        real_server = mcp_server.McpStdioServer

        def counting_build(config):
            toolkit = real_build(config)
            built.append(toolkit)
            return toolkit

        def capturing_server(*args, **kwargs):
            captured["annotation_toolkit"] = kwargs.get("annotation_toolkit")
            return real_server(*args, **kwargs)

        with mock.patch.object(mcp_server, "build_annotation_toolkit",
                               side_effect=counting_build), \
                mock.patch.object(mcp_server, "McpStdioServer",
                                  side_effect=capturing_server), \
                mock.patch.object(sys, "stdin", stdin), \
                mock.patch.object(sys, "stdout", stdout), \
                mock.patch.object(sys, "stderr", stderr):
            code = mcp_server.main([
                "--data-dir", str(self.data_dir),
                "--base-url", "http://127.0.0.1:9",
                "--client-id", "wiring-main", "--audit-log", "",
            ])

        self.assertEqual(code, 0, stderr.getvalue())
        self.assertEqual(len(built), 1, "annotation toolkit must be created once, not per request")
        self.assertIs(captured["annotation_toolkit"], built[0])
        self.assertIsInstance(built[0], AnnotationToolkit)
        self.assertFalse(built[0].write_enabled)

        responses = [json.loads(line) for line in stdout.getvalue().splitlines()
                     if line.strip()]
        self.assertEqual([item["id"] for item in responses], [1, 2, 3, 4, 5])
        self.assertIn("smartcar_suggest_annotation", responses[0]["result"]["instructions"])
        names = [tool["name"] for tool in responses[1]["result"]["tools"]]
        self.assertEqual(names, list(TOOL_NAMES) + list(ANNOTATION_TOOL_NAMES))
        self.assertNotIn(ANNOTATION_WRITE_TOOL_NAME, names)

        search = responses[2]["result"]
        self.assertFalse(search["isError"])
        self.assertEqual(search["structuredContent"]["total"], 1)
        self.assertEqual(search["structuredContent"]["items"][0]["annotation"]["var_key"],
                         self.keys["speed_left"])
        got = responses[3]["result"]
        self.assertFalse(got["isError"])
        self.assertTrue(got["structuredContent"]["found"])
        suggested = responses[4]["result"]
        self.assertFalse(suggested["isError"])
        self.assertIs(suggested["structuredContent"]["persisted"], False)
        self.assertIsNone(suggested["structuredContent"]["annotation"])
        self.assertIn("annotations=", stderr.getvalue())
        # Shutdown closed the Store connection opened for the annotation toolkit.
        with self.assertRaises(sqlite3.ProgrammingError):
            built[0].annotations.store.db.execute("SELECT 1")

    def test_server_never_exposes_write_tool_even_when_toolkit_has_grant(self):
        grant_path = self.temp_path / "annotation-grant.json"
        grant_path.write_text(json.dumps({
            "version": 1, "grant_id": "ann-grant-1", "operator": "alice",
            "build_id": BUILD_A, "var_keys": [self.keys["unannotated_temp"]],
            "max_writes": 2, "expires_at": 2_000_000_000_000,
        }), encoding="utf-8")
        write_toolkit = AnnotationToolkit(self.annotations, annotate_auth_path=str(grant_path))
        self.assertTrue(write_toolkit.write_enabled)
        self.assertIn(ANNOTATION_WRITE_TOOL_NAME, write_toolkit.tool_names)

        _, _, server = self.make_server(annotation_toolkit=write_toolkit, build=False)
        names = [tool["name"] for tool in self.listed_tools(server)]
        self.assertEqual(names, list(TOOL_NAMES) + list(ANNOTATION_TOOL_NAMES))
        self.assertNotIn(ANNOTATION_WRITE_TOOL_NAME, names)

        before = database_snapshot(self.store)
        response = call_tool(server, ANNOTATION_WRITE_TOOL_NAME, {
            "build_id": BUILD_A, "var_key": self.keys["unannotated_temp"],
            "grant_id": "ann-grant-1", "expected_revision": 0,
            "fields": {"display_name": "AI 写入"}, "confidence": 0.5,
            "force": True,
        })
        self.assertNotIn("result", response)
        self.assertEqual(response["error"]["code"], -32602)
        self.assertIn("Unknown tool", response["error"]["message"])
        self.assertEqual(database_snapshot(self.store), before)


class AnnotationWiringProtocolTests(_WiringCase):
    def test_tools_list_merges_read_only_annotation_tools(self):
        _, _, server = self.make_server()
        tools = self.listed_tools(server)
        names = [tool["name"] for tool in tools]
        self.assertEqual(names, list(TOOL_NAMES) + list(ANNOTATION_TOOL_NAMES))
        self.assertEqual(len(names), len(TOOL_NAMES) + 3)
        # Legacy tools remain listed/defined; only the three read-only tools are added.
        self.assertIn("smartcar_status", names)
        self.assertIn("smartcar_write_parameters", names)
        self.assertNotIn(ANNOTATION_WRITE_TOOL_NAME, names)
        for name in ("smartcar_manage_flash", "smartcar_control_device",
                     "smartcar_manage_firmware", "smartcar_manage_scheme",
                     "smartcar_control_recording", "smartcar_manage_retention",
                     "smartcar_archive_history", "smartcar_export_history",
                     "smartcar_manage_annotation"):
            self.assertIn(name, names)
        for forbidden in ("serial", "record_start", "connect"):
            self.assertFalse(any(forbidden in name for name in names), forbidden)

        expected = {item["name"]: item for item in annotation_tool_definitions()}
        self.assertEqual(list(expected), list(ANNOTATION_TOOL_NAMES))
        self.assertNotIn(ANNOTATION_WRITE_TOOL_NAME, expected)
        by_name = {tool["name"]: tool for tool in tools}
        self.assertEqual(len(by_name), len(tools), "duplicate tool names")
        for name in ANNOTATION_TOOL_NAMES:
            tool = by_name[name]
            self.assertEqual(tool, expected[name])
            self.assertTrue(tool["description"])
            self.assertEqual(tool["inputSchema"]["type"], "object")
            self.assertFalse(tool["inputSchema"]["additionalProperties"])
            self.assertNotIn("force", tool["inputSchema"]["properties"])
            json.dumps(tool, ensure_ascii=False)

    def test_initialize_instructions_cover_read_only_annotation_tools(self):
        _, _, server = self.make_server()
        response = server.handle_message({
            "jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                       "clientInfo": {"name": "wiring", "version": "1"}},
        })
        result = response["result"]
        self.assertEqual(result["serverInfo"]["name"], "smartcar-debug-mcp")
        instructions = result["instructions"]
        for name in ANNOTATION_TOOL_NAMES:
            self.assertIn(name, instructions)
        self.assertIn("smartcar_annotate_variable 原型不注册", instructions)
        self.assertIn("smartcar_manage_annotation", instructions)
        self.assertIn("smartcar_write_parameters", instructions)

    def test_search_annotations_dispatch_and_semantics(self):
        client, _, server = self.make_server()
        before = database_snapshot(self.store)
        payload = self.ok_result(call_tool(server, "smartcar_search_annotations",
                                           {"tag": "速度"}))
        self.assertEqual(payload["total"], 1)
        self.assertEqual(payload["limit"], 50)
        self.assertEqual(payload["offset"], 0)
        self.assertFalse(payload["has_more"])
        self.assertEqual(payload["query"]["tag"], "速度")
        item = payload["items"][0]
        self.assertEqual(item["annotation"]["var_key"], self.keys["speed_left"])
        self.assertEqual(item["annotation"]["display_name"], "左轮实际速度")
        self.assertEqual(item["annotation"]["provenance"], "manual")
        self.assertEqual(item["variable"]["name"], "speed_left")
        self.assertEqual(item["variable"]["file"], "control/speed_control.c")
        self.assertEqual(payload["annotation_semantics"], ANNOTATION_SEMANTICS)
        self.assertEqual(payload["annotation_semantics"]["state"], "current_at_query_time")
        self.assertIs(payload["annotation_semantics"]["is_recording_snapshot"], False)

        by_key = self.ok_result(call_tool(server, "smartcar_search_annotations",
                                          {"var_key": self.keys["speed_left"]}))
        self.assertEqual([entry["annotation"]["var_key"] for entry in by_key["items"]],
                         [self.keys["speed_left"]])
        by_query = self.ok_result(call_tool(server, "smartcar_search_annotations",
                                            {"query": "左轮"}))
        self.assertEqual(by_query["total"], 1)
        empty = self.ok_result(call_tool(server, "smartcar_search_annotations",
                                         {"query": "不存在的检索词"}))
        self.assertEqual(empty["total"], 0)
        self.assertEqual(empty["items"], [])
        self.assertIn("hint", empty)
        self.assertEqual(client.calls, [])
        self.assertEqual(database_snapshot(self.store), before)

    def test_get_annotation_dispatch_found_unannotated_and_unknown(self):
        client, _, server = self.make_server()
        before = database_snapshot(self.store)
        found = self.ok_result(call_tool(server, "smartcar_get_annotation", {
            "build_id": BUILD_A, "var_key": self.keys["speed_left"]}))
        self.assertIs(found["found"], True)
        self.assertEqual(found["annotation"]["display_name"], "左轮实际速度")
        self.assertEqual(found["annotation"]["revision"], 1)
        self.assertEqual(found["variable"]["name"], "speed_left")
        self.assertEqual(found["variable"]["type_name"], "float")
        self.assertEqual(found["annotation_semantics"], ANNOTATION_SEMANTICS)

        unannotated = self.ok_result(call_tool(server, "smartcar_get_annotation", {
            "build_id": BUILD_A, "var_key": self.keys["unannotated_temp"]}))
        self.assertIs(unannotated["found"], False)
        self.assertIsNone(unannotated["annotation"])
        self.assertEqual(unannotated["variable"]["name"], "unannotated_temp")
        self.assertEqual(unannotated["variable"]["file"], "sensor/temp.c")
        self.assertIn("hint", unannotated)

        unknown = self.ok_result(call_tool(server, "smartcar_get_annotation", {
            "build_id": BUILD_A, "var_key": UNKNOWN_KEY}))
        self.assertIs(unknown["found"], False)
        self.assertIsNone(unknown["annotation"])
        self.assertIsNone(unknown["variable"])
        self.assertEqual(client.calls, [])
        self.assertEqual(database_snapshot(self.store), before)

    def test_suggest_annotation_returns_candidate_without_persisting(self):
        client, _, server = self.make_server()
        before = database_snapshot(self.store)
        annotation_rows = self.store.db.execute(
            f"SELECT COUNT(*) FROM {TABLE}").fetchone()[0]
        revision_rows = self.store.db.execute(
            f"SELECT COUNT(*) FROM {REVISION_TABLE}").fetchone()[0]
        payload = self.ok_result(call_tool(server, "smartcar_suggest_annotation", {
            "build_id": BUILD_A, "var_key": self.keys["unannotated_temp"],
            "source_text": SOURCE_TEMP}))
        self.assertIs(payload["persisted"], False)
        self.assertIs(payload["requires_confirmation"], True)
        self.assertEqual(payload["provenance"], "code-ai")
        self.assertEqual(payload["build_id"], BUILD_A)
        self.assertEqual(payload["var_key"], self.keys["unannotated_temp"])
        self.assertIsNone(payload["annotation"])
        self.assertIs(payload["ai_overwrite_protected"], False)
        self.assertEqual(len(payload["candidates"]), 1)
        self.assertIsNotNone(payload["candidate"])
        self.assertEqual(payload["candidate"], payload["candidates"][0])
        self.assertEqual(payload["candidate"]["fields"]["description"], "板载温度读数")
        self.assertEqual(payload["candidate"]["fields"]["unit"], "°C")
        self.assertEqual(payload["annotation_semantics"], ANNOTATION_SEMANTICS)
        self.assertIn("persisted=false", payload["hint"])
        self.assertEqual(client.calls, [])

        # No annotation/tag/revision row was written; get/search still miss it.
        self.assertEqual(database_snapshot(self.store), before)
        self.assertEqual(self.store.db.execute(
            f"SELECT COUNT(*) FROM {TABLE}").fetchone()[0], annotation_rows)
        self.assertEqual(self.store.db.execute(
            f"SELECT COUNT(*) FROM {REVISION_TABLE}").fetchone()[0], revision_rows)
        follow_up = self.ok_result(call_tool(server, "smartcar_get_annotation", {
            "build_id": BUILD_A, "var_key": self.keys["unannotated_temp"]}))
        self.assertIs(follow_up["found"], False)
        searched = self.ok_result(call_tool(server, "smartcar_search_annotations", {
            "build_id": BUILD_A, "var_key": self.keys["unannotated_temp"]}))
        self.assertEqual(searched["total"], 0)

    def test_suggest_annotation_on_manual_annotation_is_protected(self):
        _, _, server = self.make_server()
        before = database_snapshot(self.store)
        payload = self.ok_result(call_tool(server, "smartcar_suggest_annotation", {
            "build_id": BUILD_A, "var_key": self.keys["speed_left"],
            "source_text": SOURCE_LEFT}))
        self.assertIs(payload["persisted"], False)
        self.assertIs(payload["ai_overwrite_protected"], True)
        self.assertEqual(payload["annotation"]["display_name"], "左轮实际速度")
        self.assertEqual(payload["annotation"]["provenance"], "manual")
        self.assertEqual(payload["annotation"], self.seeded["left"])
        self.assertTrue(any("manual" in text for text in payload["warnings"]))
        self.assertIn("manual", payload["hint"])
        self.assertIsNotNone(payload["candidate"])
        self.assertEqual(database_snapshot(self.store), before)

    def test_suggest_rejects_force_save_provider_and_paths_as_arguments(self):
        _, _, server = self.make_server()
        before = database_snapshot(self.store)
        base = {"build_id": BUILD_A, "var_key": self.keys["unannotated_temp"],
                "source_text": SOURCE_TEMP}
        for extra in ({"force": True}, {"force": False}, {"save": True},
                      {"persisted": True}, {"provider": "evil"},
                      {"source_file": "C:/Windows/win.ini"}, {"source_path": "x"},
                      {"path": "x"}):
            with self.subTest(extra=extra):
                self.error_result(call_tool(server, "smartcar_suggest_annotation",
                                            {**base, **extra}), "INVALID_ARGUMENT")
        self.assertEqual(database_snapshot(self.store), before)

    def test_suggest_unknown_variable_and_missing_source_are_tool_errors(self):
        _, _, server = self.make_server()
        before = database_snapshot(self.store)
        unknown = self.error_result(call_tool(server, "smartcar_suggest_annotation", {
            "build_id": BUILD_A, "var_key": UNKNOWN_KEY,
            "source_text": SOURCE_TEMP}), "VARIABLE_NOT_FOUND")
        self.assertEqual(unknown["error"]["details"]["var_key"], UNKNOWN_KEY)
        missing_source = self.error_result(call_tool(
            server, "smartcar_suggest_annotation", {
                "build_id": BUILD_A, "var_key": self.keys["unannotated_temp"]}),
            "INVALID_ARGUMENT")
        self.assertIn("source_text", missing_source["error"]["message"])
        self.assertEqual(database_snapshot(self.store), before)

    def test_parameter_errors_are_is_error_results_without_writes(self):
        client, _, server = self.make_server()
        before = database_snapshot(self.store)
        cases = [
            ("smartcar_search_annotations", {"limit": 0}, "INVALID_ARGUMENT"),
            ("smartcar_search_annotations", {"limit": 501}, "INVALID_ARGUMENT"),
            ("smartcar_search_annotations", {"limit": "5"}, "INVALID_ARGUMENT"),
            ("smartcar_search_annotations", {"offset": -1}, "INVALID_ARGUMENT"),
            ("smartcar_search_annotations", {"provenance": "bogus"}, "INVALID_ARGUMENT"),
            ("smartcar_search_annotations", {"build_id": "bad id"}, "INVALID_ARGUMENT"),
            ("smartcar_search_annotations", {"var_key": "bad key"}, "INVALID_ARGUMENT"),
            ("smartcar_search_annotations", {"force": True}, "INVALID_ARGUMENT"),
            ("smartcar_get_annotation", {"build_id": BUILD_A}, "INVALID_ARGUMENT"),
            ("smartcar_get_annotation", {"var_key": self.keys["speed_left"]},
             "INVALID_ARGUMENT"),
            ("smartcar_get_annotation", {"build_id": "bad id",
                                         "var_key": self.keys["speed_left"]},
             "INVALID_ARGUMENT"),
            ("smartcar_get_annotation", {"build_id": BUILD_A,
                                         "var_key": self.keys["speed_left"],
                                         "force": True}, "INVALID_ARGUMENT"),
            ("smartcar_suggest_annotation", {"build_id": BUILD_A,
                                             "var_key": self.keys["unannotated_temp"],
                                             "source_text": 123}, "INVALID_ARGUMENT"),
            ("smartcar_suggest_annotation", {"build_id": BUILD_A,
                                             "var_key": self.keys["unannotated_temp"],
                                             "source_text": "x" * 500_001},
             "INVALID_ARGUMENT"),
            ("smartcar_suggest_annotation", {"build_id": "bad id",
                                             "var_key": self.keys["unannotated_temp"],
                                             "source_text": SOURCE_TEMP},
             "INVALID_ARGUMENT"),
        ]
        for name, arguments, code in cases:
            with self.subTest(name=name, arguments=str(arguments)[:100]):
                self.error_result(call_tool(server, name, arguments), code)
        self.assertEqual(database_snapshot(self.store), before)
        self.assertEqual(client.calls, [])

    def test_unknown_tools_protocol_errors_and_write_tool_stay_unknown(self):
        _, _, server = self.make_server()
        before = database_snapshot(self.store)

        for name in ("smartcar_delete_everything", ANNOTATION_WRITE_TOOL_NAME):
            with self.subTest(name=name):
                arguments = {}
                if name == ANNOTATION_WRITE_TOOL_NAME:
                    arguments = {"build_id": BUILD_A,
                                 "var_key": self.keys["unannotated_temp"],
                                 "force": True}
                response = call_tool(server, name, arguments)
                self.assertNotIn("result", response)
                self.assertEqual(response["error"]["code"], -32602)
                self.assertIn("Unknown tool", response["error"]["message"])

        missing_name = server.handle_message({
            "jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"arguments": {}}})
        self.assertEqual(missing_name["error"]["code"], -32602)
        self.assertIn("缺少工具 name", missing_name["error"]["message"])
        bad_name = server.handle_message({
            "jsonrpc": "2.0", "id": 4, "method": "tools/call",
            "params": {"name": 5, "arguments": {}}})
        self.assertEqual(bad_name["error"]["code"], -32602)
        bad_arguments = server.handle_message({
            "jsonrpc": "2.0", "id": 5, "method": "tools/call",
            "params": {"name": "smartcar_search_annotations", "arguments": ["x"]}})
        self.assertNotIn("result", bad_arguments)
        self.assertEqual(bad_arguments["error"]["code"], -32602)
        self.assertIn("arguments", bad_arguments["error"]["message"])
        self.assertEqual(database_snapshot(self.store), before)

    def test_legacy_gateway_tools_still_dispatch_on_the_same_server(self):
        client, _, server = self.make_server()
        status = self.ok_result(call_tool(server, "smartcar_status", {}))
        self.assertTrue(status["connected"])
        self.assertEqual(status["gateway"]["mode"], "host")
        self.assertEqual(status["gateway"]["version"], "0.4.3")
        self.assertEqual(status["mcp"]["client_id"], "mcp:annotation-wiring")
        self.assertEqual(status["mcp"]["server"], "smartcar-debug-mcp")
        self.assertEqual(client.calls, [("GET", "/api/v1/health")])

        bad = self.error_result(call_tool(server, "smartcar_subscribe", {
            "device_id": "x", "variables": {"a": 1}, "extra": 1}), "INVALID_ARGUMENT")
        self.assertIn("extra", bad["error"]["message"])
        self.assertEqual(client.calls, [("GET", "/api/v1/health")])

    def test_annotation_calls_bypass_gateway_http_and_never_write(self):
        client, _, server = self.make_server()
        before = database_snapshot(self.store)
        self.ok_result(call_tool(server, "smartcar_search_annotations", {}))
        self.ok_result(call_tool(server, "smartcar_get_annotation", {
            "build_id": BUILD_A, "var_key": self.keys["speed_left"]}))
        self.ok_result(call_tool(server, "smartcar_suggest_annotation", {
            "build_id": BUILD_A, "var_key": self.keys["unannotated_temp"],
            "source_text": SOURCE_TEMP}))
        self.assertEqual(client.calls, [])
        self.assertEqual(database_snapshot(self.store), before)
        self.assertEqual(self.store.db.execute(
            f"SELECT COUNT(*) FROM {REVISION_TABLE}").fetchone()[0], 2)

    def test_server_without_annotation_toolkit_keeps_legacy_surface(self):
        client, toolkit, server = self.make_server(build=False)
        self.assertIsNone(server.annotation_toolkit)
        names = [tool["name"] for tool in self.listed_tools(server)]
        self.assertEqual(names, list(TOOL_NAMES))
        response = call_tool(server, "smartcar_search_annotations", {})
        self.assertNotIn("result", response)
        self.assertEqual(response["error"]["code"], -32602)
        self.assertIn("Unknown tool", response["error"]["message"])
        status = self.ok_result(call_tool(server, "smartcar_status", {}))
        self.assertTrue(status["connected"])
        self.assertEqual(client.calls, [("GET", "/api/v1/health")])


class AnnotationStdioSubprocessTests(unittest.TestCase):
    """Real ``python -m smartcar_debug.mcp_server`` process over newline stdio."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="smartcar-annotation-stdio-")
        self.addCleanup(temporary.cleanup)
        self.data_dir = Path(temporary.name) / "host"
        store = Store(self.data_dir)
        self.keys = {name: variable_key(BUILD_A, name) for name, *_ in SPECS}
        try:
            store.insert(make_index(BUILD_A), source="tests")
            annotations = VariableAnnotations(store)
            try:
                seed_annotations(annotations, self.keys)
            finally:
                annotations.close()
        finally:
            store.db.close()
        gc.collect()

    def test_real_stdio_subprocess_reads_seeded_shared_data_dir(self):
        env = dict(os.environ)
        env["PYTHONPATH"] = str(ROOT / "gateway") + os.pathsep + env.get("PYTHONPATH", "")
        env["PYTHONWARNINGS"] = "ignore"
        env["PYTHONIOENCODING"] = "utf-8"
        for name in ("SMARTCAR_MCP_DATA_DIR", "SMARTCAR_MCP_BASE_URL", "HOST_URL",
                     "SMARTCAR_MCP_TOKEN", "SMARTCAR_MCP_WRITE_AUTH",
                     "SMARTCAR_MCP_CLIENT_ID"):
            env.pop(name, None)
        command = [
            sys.executable, "-m", "smartcar_debug.mcp_server",
            "--data-dir", str(self.data_dir),
            "--base-url", "http://127.0.0.1:9",
            "--client-id", "wiring-e2e",
            "--audit-log", "",
        ]
        process = subprocess.Popen(
            command, cwd=str(ROOT), env=env, stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            encoding="utf-8", errors="replace", bufsize=1)
        watchdog = threading.Timer(
            30, lambda: process.poll() is None and process.kill())
        watchdog.daemon = True
        watchdog.start()
        try:
            def exchange(message):
                process.stdin.write(json.dumps(message, ensure_ascii=False) + "\n")
                process.stdin.flush()
                line = process.stdout.readline()
                if not line:
                    self.fail("MCP server closed stdout unexpectedly: "
                              + process.stderr.read())
                return json.loads(line)

            init = exchange({
                "jsonrpc": "2.0", "id": 1, "method": "initialize",
                "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                           "clientInfo": {"name": "wiring-e2e", "version": "1"}}})
            self.assertEqual(init["result"]["serverInfo"]["name"],
                             "smartcar-debug-mcp")
            self.assertIn("smartcar_suggest_annotation",
                          init["result"]["instructions"])
            process.stdin.write(json.dumps(
                {"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n")
            process.stdin.flush()

            listed = exchange({"jsonrpc": "2.0", "id": 2, "method": "tools/list",
                               "params": {}})
            names = [tool["name"] for tool in listed["result"]["tools"]]
            self.assertEqual(names, list(TOOL_NAMES) + list(ANNOTATION_TOOL_NAMES))
            self.assertNotIn(ANNOTATION_WRITE_TOOL_NAME, names)

            search = exchange({
                "jsonrpc": "2.0", "id": 3, "method": "tools/call",
                "params": {"name": "smartcar_search_annotations",
                           "arguments": {"tag": "速度"}}})["result"]
            self.assertFalse(search["isError"])
            self.assertEqual(search["structuredContent"]["total"], 1)
            self.assertEqual(
                search["structuredContent"]["items"][0]["annotation"]["var_key"],
                self.keys["speed_left"])

            got = exchange({
                "jsonrpc": "2.0", "id": 4, "method": "tools/call",
                "params": {"name": "smartcar_get_annotation",
                           "arguments": {"build_id": BUILD_A,
                                         "var_key": self.keys["battery_voltage"]}}})["result"]
            self.assertFalse(got["isError"])
            self.assertTrue(got["structuredContent"]["found"])
            self.assertEqual(got["structuredContent"]["annotation"]["provenance"],
                             "code-ai")

            suggested = exchange({
                "jsonrpc": "2.0", "id": 5, "method": "tools/call",
                "params": {"name": "smartcar_suggest_annotation",
                           "arguments": {"build_id": BUILD_A,
                                         "var_key": self.keys["unannotated_temp"],
                                         "source_text": SOURCE_TEMP}}})["result"]
            self.assertFalse(suggested["isError"])
            self.assertIs(suggested["structuredContent"]["persisted"], False)
            self.assertIsNone(suggested["structuredContent"]["annotation"])
            self.assertIsNotNone(suggested["structuredContent"]["candidate"])

            invalid = exchange({
                "jsonrpc": "2.0", "id": 6, "method": "tools/call",
                "params": {"name": "smartcar_search_annotations",
                           "arguments": {"limit": 0}}})["result"]
            self.assertTrue(invalid["isError"])
            self.assertEqual(invalid["structuredContent"]["error"]["code"],
                             "INVALID_ARGUMENT")

            process.stdin.close()
            process.wait(timeout=15)
            if process.returncode != 0:
                self.fail(f"MCP server exited with {process.returncode}: "
                          + process.stderr.read())
            self.assertEqual(process.stdout.read().strip(), "")
        finally:
            watchdog.cancel()
            if process.poll() is None:
                process.kill()
                process.wait(timeout=5)
            for stream in (process.stdin, process.stdout, process.stderr):
                try:
                    stream.close()
                except Exception:  # noqa: BLE001 - test cleanup
                    pass

        # Re-open the same data dir after the MCP process exited: suggest persisted nothing.
        store = Store(self.data_dir)
        try:
            annotations = VariableAnnotations(store)
            try:
                self.assertIsNone(
                    annotations.get(BUILD_A, self.keys["unannotated_temp"]))
                self.assertEqual(
                    annotations.get(BUILD_A, self.keys["speed_left"])["display_name"],
                    "左轮实际速度")
            finally:
                annotations.close()
        finally:
            store.db.close()


if __name__ == "__main__":
    unittest.main()
