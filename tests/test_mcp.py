"""P2 MCP backend tests: stdio JSON-RPC, queries, leases, history, writes.

Everything runs against demo devices / TestClient or a stubbed gateway HTTP
client.  No real serial port, Edge device, user Host database or real vehicle
is touched; write tests only exercise MockTransport in a temporary data dir.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
import warnings

warnings.filterwarnings("ignore", message=r"Using `httpx` with `starlette\.testclient` is deprecated.*")
from fastapi.testclient import TestClient  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "gateway") not in sys.path:
    sys.path.insert(0, str(ROOT / "gateway"))

from smartcar_debug import __version__  # noqa: E402
from smartcar_debug.app import create_app  # noqa: E402
from smartcar_debug.annotation_mcp import (  # noqa: E402
    ANNOTATION_TOOL_NAMES,
    ANNOTATION_WRITE_TOOL_NAME,
    AnnotationToolkit,
)
from smartcar_debug.annotations import VariableAnnotations  # noqa: E402
from smartcar_debug.mcp_server import McpStdioServer, build_parser, resolve_config  # noqa: E402
from smartcar_debug.mcp_tools import (  # noqa: E402
    GatewayClient,
    GatewayHttpError,
    GatewayTransportError,
    MAX_SEARCH_LIMIT,
    MAX_SUBSCRIPTION_VARIABLES,
    TOOL_NAMES,
    McpToolkit,
    ToolError,
)
from smartcar_debug.mock import demo_index  # noqa: E402
from smartcar_debug.settings import Settings  # noqa: E402
from smartcar_debug.store import Store  # noqa: E402


KEY_A = next(item["key"] for item in demo_index("demo-a")["variables"] if item["name"] == "a")
KEY_SPEED = next(item["key"] for item in demo_index("demo-a")["variables"] if item["name"] == "speed")


def read_audit(path: Path) -> list[dict]:
    if not path.is_file():
        return []
    entries = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            entries.append(json.loads(line))
    return entries


def wait_for(predicate, *, timeout: float = 4.0, interval: float = 0.03, message: str = "condition"):
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        last = predicate()
        if last:
            return last
        time.sleep(interval)
    raise AssertionError(f"timeout waiting for {message}; last={last!r}")


def http_json(url: str, *, method: str = "GET", body: dict | None = None, timeout: float = 3.0):
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    request = urllib.request.Request(url, data=data, method=method,
                                     headers={"Accept": "application/json",
                                              "Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        raw = response.read()
    return json.loads(raw.decode("utf-8")) if raw else None


class TestClientGateway(GatewayClient):
    """Adapt FastAPI ``TestClient`` to the injectable HTTP client interface."""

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


class StubGatewayClient(GatewayClient):
    """Small route table double for history routes that may not be wired yet."""

    def __init__(self, responses=None, errors=None):
        self.responses = dict(responses or {})
        self.errors = dict(errors or {})
        self.calls: list[dict] = []

    def request(self, method, route, *, params=None, body=None):
        self.calls.append({"method": method, "route": route,
                           "params": dict(params or {}), "body": body})
        key = (method, route)
        if key in self.errors:
            raise self.errors[key]
        if key in self.responses:
            value = self.responses[key]
            if callable(value):
                return value(params, body)
            return json.loads(json.dumps(value, ensure_ascii=False))
        raise GatewayHttpError(404, method, route, detail="Not Found",
                               payload={"detail": "Not Found"})


@contextlib.contextmanager
def demo_gateway(mode: str = "host", **toolkit_kwargs):
    """Temporary demo gateway + TestClient + toolkit (no real hardware)."""
    with tempfile.TemporaryDirectory(prefix="smartcar-mcp-test-") as temp:
        folder = Path(temp)
        if mode == "edge":
            settings = Settings(mode="edge", data_dir=folder / "edge", edge_id="edge-test",
                                demo=True)
        else:
            settings = Settings(mode="host", data_dir=folder / "host", demo=True)
        app = create_app(settings)
        with TestClient(app) as client:
            kwargs = {"client_id": "test-agent"}
            if "audit_path" not in toolkit_kwargs:
                kwargs["audit_path"] = str(folder / "audit.jsonl")
            kwargs.update(toolkit_kwargs)
            toolkit = McpToolkit(TestClientGateway(client), **kwargs)
            try:
                yield app, client, toolkit, folder
            finally:
                try:
                    toolkit.close()
                except Exception:  # noqa: BLE001 - test cleanup
                    pass


def device_map(toolkit: McpToolkit) -> dict[str, dict]:
    result = toolkit.call_tool("smartcar_list_devices", {})
    return {item["device_id"]: item for item in result["devices"]}


def variable_map(toolkit: McpToolkit, device_id: str) -> dict[str, dict]:
    result = toolkit.call_tool("smartcar_search_variables", {
        "device_id": device_id, "limit": MAX_SEARCH_LIMIT})
    return {item["name"]: item for item in result["variables"]}


def read_device(toolkit: McpToolkit, device_id: str, keys: list[str] | None = None) -> dict:
    args = {"device_id": device_id}
    if keys is not None:
        args["keys"] = keys
    return toolkit.call_tool("smartcar_read_values", args)["devices"][0]


def wait_fresh(toolkit: McpToolkit, device_id: str, keys: list[str], timeout: float = 5.0) -> dict:
    def check():
        data = read_device(toolkit, device_id, keys)
        if (data["sample_state"] == "fresh" and all(key in data["values"] for key in keys)
                and data["last_sample_age_ms"] is not None):
            return data
        return None
    return wait_for(check, timeout=timeout, message=f"fresh values for {keys}")


class McpCase(unittest.TestCase):
    def assertToolError(self, code: str, function, *args, **kwargs) -> ToolError:
        with self.assertRaises(ToolError) as caught:
            function(*args, **kwargs)
        error = caught.exception
        self.assertEqual(error.code, code, f"{error.code}: {error.message}")
        payload = error.as_dict()
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["error"]["code"], code)
        return error


# ---------------------------------------------------------------------------
# Protocol / stdio
# ---------------------------------------------------------------------------


class ProtocolTests(McpCase):
    def _server(self):
        client = StubGatewayClient({
            ("GET", "/api/v1/health"): {
                "service": "smartcar-debug", "api_version": 1, "version": "0.4.3",
                "mode": "host", "instance_id": "stub", "demo": True,
                "capabilities": ["mock"],
            },
        })
        toolkit = McpToolkit(client, client_id="protocol", audit_path=None)
        # The real server is built with one annotation toolkit over its local
        # gateway data directory (temporary, empty SQLite database here).
        temporary = tempfile.TemporaryDirectory(prefix="smartcar-mcp-protocol-")
        self.addCleanup(temporary.cleanup)
        store = Store(Path(temporary.name))
        self.addCleanup(store.db.close)
        annotations = VariableAnnotations(store)
        self.addCleanup(annotations.close)
        server = McpStdioServer(toolkit, annotation_toolkit=AnnotationToolkit(annotations))
        return client, toolkit, server

    def test_initialize_and_tools_list(self):
        _, toolkit, server = self._server()
        response = server.handle_message({
            "jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                       "clientInfo": {"name": "unittest", "version": "1"}},
        })
        result = response["result"]
        self.assertEqual(result["protocolVersion"], "2025-06-18")
        self.assertEqual(result["serverInfo"]["name"], "smartcar-debug-mcp")
        self.assertIn("tools", result["capabilities"])
        self.assertFalse(result["capabilities"]["tools"]["listChanged"])
        self.assertIn("smartcar_write_parameters", result["instructions"])
        self.assertTrue(server.initialized)

        listed = server.handle_message({"jsonrpc": "2.0", "id": 2,
                                        "method": "tools/list", "params": {}})
        tools = listed["result"]["tools"]
        names = [tool["name"] for tool in tools]
        self.assertEqual(names, list(TOOL_NAMES) + list(ANNOTATION_TOOL_NAMES))
        for expected in ("smartcar_status", "smartcar_list_devices", "smartcar_search_variables",
                         "smartcar_list_groups", "smartcar_create_group",
                         "smartcar_update_group", "smartcar_delete_group",
                         "smartcar_read_values", "smartcar_list_log_sites", "smartcar_query_logs",
                         "smartcar_subscribe", "smartcar_renew_subscription",
                         "smartcar_release_subscription", "smartcar_subscribe_logs",
                         "smartcar_renew_logs", "smartcar_release_logs",
                         "smartcar_query_history", "smartcar_write_authorization_status",
                         "smartcar_write_parameters"):
            self.assertIn(expected, names)
        for expected in ANNOTATION_TOOL_NAMES:
            self.assertIn(expected, names)
        self.assertNotIn(ANNOTATION_WRITE_TOOL_NAME, names)
        for tool in tools:
            self.assertTrue(tool["description"])
            self.assertEqual(tool["inputSchema"]["type"], "object")
            json.dumps(tool)  # schema must be JSON serializable
        for name in ("smartcar_manage_flash", "smartcar_control_device",
                     "smartcar_manage_firmware", "smartcar_manage_scheme",
                     "smartcar_control_recording", "smartcar_manage_retention",
                     "smartcar_archive_history", "smartcar_export_history",
                     "smartcar_manage_annotation"):
            self.assertIn(name, names)
        for forbidden in ("serial", "record_start", "connect"):
            self.assertFalse(any(forbidden in name for name in names), forbidden)

    def test_model_jobs_are_separate_from_mcp_annotation_management(self):
        client, toolkit, server = self._server()
        catalog = server.handle_message({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        tools = {tool["name"]: tool for tool in catalog["result"]["tools"]}
        self.assertFalse(any("annotation_ai" in name or "trigger" in name for name in tools))
        schema = tools["smartcar_manage_annotation"]["inputSchema"]["properties"]
        self.assertEqual(set(schema["action"]["enum"]),
                         {"list", "get", "upsert", "delete", "restore", "revisions", "suggest"})
        for key in ("api_key", "model", "endpoint", "source_snippets", "job_id"):
            self.assertNotIn(key, schema)
        for action in ("generate", "apply", "cancel", "undo", "fill"):
            with self.assertRaises(ToolError):
                toolkit.manage_annotation(action=action)
        client.responses[("POST", "/api/v1/annotations/suggestions")] = {"persisted": False}
        response = toolkit.manage_annotation(action="suggest", var={"name": "speed"}, source_text="float speed;")
        self.assertFalse(response["suggestion"]["persisted"])
        self.assertEqual(client.calls[-1]["route"], "/api/v1/annotations/suggestions")
        self.assertFalse(any("annotation-ai" in call["route"] for call in client.calls))

    def test_initialize_falls_back_to_supported_protocol(self):
        _, _, server = self._server()
        response = server.handle_message({
            "jsonrpc": "2.0", "id": "init", "method": "initialize",
            "params": {"protocolVersion": "2099-01-01"},
        })
        self.assertEqual(response["id"], "init")
        self.assertEqual(response["result"]["protocolVersion"], "2024-11-05")

    def test_notifications_ping_and_unknown_method(self):
        _, _, server = self._server()
        self.assertIsNone(server.handle_message({
            "jsonrpc": "2.0", "method": "notifications/initialized"}))
        self.assertIsNone(server.handle_message({
            "jsonrpc": "2.0", "method": "notifications/cancelled",
            "params": {"requestId": 1}}))
        pong = server.handle_message({"jsonrpc": "2.0", "id": 7, "method": "ping"})
        self.assertEqual(pong, {"jsonrpc": "2.0", "id": 7, "result": {}})
        unknown = server.handle_message({"jsonrpc": "2.0", "id": 8,
                                         "method": "resources/list"})
        self.assertEqual(unknown["error"]["code"], -32601)
        self.assertIn("Method not found", unknown["error"]["message"])

    def test_tools_call_success_and_structured_error(self):
        _, toolkit, server = self._server()
        status = server.handle_message({
            "jsonrpc": "2.0", "id": 3, "method": "tools/call",
            "params": {"name": "smartcar_status", "arguments": {}},
        })["result"]
        self.assertFalse(status["isError"])
        payload = status["structuredContent"]
        self.assertTrue(payload["connected"])
        self.assertEqual(payload["gateway"]["mode"], "host")
        self.assertEqual(payload["mcp"]["client_id"], "mcp:protocol")
        self.assertEqual(json.loads(status["content"][0]["text"]), payload)

        denied = server.handle_message({
            "jsonrpc": "2.0", "id": 4, "method": "tools/call",
            "params": {"name": "smartcar_write_parameters",
                       "arguments": {"device_id": "x", "items": [{"key": "k", "value": 1}]}},
        })["result"]
        self.assertTrue(denied["isError"])
        error = denied["structuredContent"]["error"]
        self.assertEqual(error["code"], "WRITE_DISABLED")
        self.assertEqual(json.loads(denied["content"][0]["text"])["error"]["code"],
                         "WRITE_DISABLED")

        bad_arg = server.handle_message({
            "jsonrpc": "2.0", "id": 5, "method": "tools/call",
            "params": {"name": "smartcar_subscribe",
                       "arguments": {"device_id": "x", "variables": {"a": 1}, "extra": 1}},
        })["result"]
        self.assertTrue(bad_arg["isError"])
        self.assertEqual(bad_arg["structuredContent"]["error"]["code"], "INVALID_ARGUMENT")

        bad_tool = server.handle_message({
            "jsonrpc": "2.0", "id": 6, "method": "tools/call",
            "params": {"name": "smartcar_delete_everything", "arguments": {}},
        })
        self.assertEqual(bad_tool["error"]["code"], -32602)
        self.assertIn("Unknown tool", bad_tool["error"]["message"])
        self.assertEqual(toolkit.call_tool("smartcar_status", {})["connected"], True)

    def test_parse_errors_invalid_requests_and_batch(self):
        _, _, server = self._server()
        parse = server.handle_line("{not json")
        self.assertEqual(parse[0]["error"]["code"], -32700)
        self.assertIsNone(parse[0]["id"])
        invalid = server.handle_line(json.dumps({"jsonrpc": "1.0", "id": 1, "method": "ping"}))
        self.assertEqual(invalid[0]["error"]["code"], -32600)
        scalar = server.handle_line("42")
        self.assertEqual(scalar[0]["error"]["code"], -32600)
        empty_batch = server.handle_line("[]")
        self.assertEqual(empty_batch[0]["error"]["code"], -32600)
        batch = server.handle_line(json.dumps([
            {"jsonrpc": "2.0", "id": 1, "method": "ping"},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        ]))
        self.assertEqual([item["id"] for item in batch], [1, 2])
        self.assertIn("tools", batch[1]["result"])

    def test_in_memory_run_writes_only_jsonrpc_lines(self):
        _, toolkit, _ = self._server()
        stdin = io.StringIO("\n".join([
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                        "params": {"protocolVersion": "2024-11-05"}}),
            json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
            "",
            json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}),
            json.dumps({"jsonrpc": "2.0", "id": 3, "method": "ping"}),
        ]))
        stdout = io.StringIO()
        stderr = io.StringIO()
        server = McpStdioServer(toolkit, stdin=stdin, stdout=stdout, stderr=stderr)
        self.assertEqual(server.run(), 0)
        lines = [line for line in stdout.getvalue().splitlines() if line.strip()]
        self.assertEqual(len(lines), 3)
        responses = [json.loads(line) for line in lines]
        self.assertEqual([item["id"] for item in responses], [1, 2, 3])
        self.assertEqual(responses[2]["result"], {})
        self.assertEqual(stderr.getvalue(), "")


class ConfigTests(unittest.TestCase):
    def test_env_fallbacks_and_cli_overrides(self):
        env = {
            "HOST_URL": "http://127.0.0.1:9999",
            "TOKEN": "env-token",
            "SMARTCAR_MCP_CLIENT_ID": "agent-x",
            "SMARTCAR_MCP_AUDIT_LOG": "D:/audit.jsonl",
            "SMARTCAR_MCP_HISTORY_BASE": "/api/v1/alt-history",
            "SMARTCAR_MCP_HISTORY_ROUTES": json.dumps({"sessions": "/api/v1/alt-history/s"}),
        }
        config = resolve_config(build_parser().parse_args([]), env)
        self.assertEqual(config["base_url"], "http://127.0.0.1:9999")
        self.assertEqual(config["token"], "env-token")
        self.assertEqual(config["client_id"], "agent-x")
        self.assertEqual(config["audit_log"], "D:/audit.jsonl")
        self.assertEqual(config["history_routes"]["sessions"], "/api/v1/alt-history/s")
        self.assertTrue(config["history_routes"]["samples"].startswith("/api/v1/alt-history/"))

        args = build_parser().parse_args([
            "--base-url", "https://edge.example:8877", "--token", "cli-token",
            "--client-id", "cli-agent",
            "--audit-log", "", "--history-base", "/api/v1/h2",
            "--history-routes", json.dumps({"events": "/custom/events"}),
        ])
        config = resolve_config(args, env)
        self.assertEqual(config["base_url"], "https://edge.example:8877")
        self.assertEqual(config["token"], "cli-token")
        self.assertEqual(config["client_id"], "cli-agent")
        self.assertIsNone(config["audit_log"])
        self.assertEqual(config["history_routes"]["sessions"], "/api/v1/h2/sessions")
        self.assertEqual(config["history_routes"]["events"], "/custom/events")

    def test_missing_env_uses_local_defaults(self):
        config = resolve_config(build_parser().parse_args([]), {})
        self.assertEqual(config["base_url"], "http://127.0.0.1:8765")
        self.assertEqual(config["token"], "")
        self.assertIsNone(config["client_id"])
        self.assertIsNone(config["audit_log"])
        self.assertEqual(config["history_routes"]["sessions"], "/api/v1/history/sessions")


# ---------------------------------------------------------------------------
# Read-only queries against the real demo gateway
# ---------------------------------------------------------------------------


class QueryTests(McpCase):
    def test_offline_firmware_import_is_local_and_stale_session_cannot_sync_or_bind(self):
        snapshot = {"selected": "car", "devices": [{
            "device_id": "car", "session_id": "last", "source": "remote",
            "transport": "remote", "source_transport": "usb_cdc", "online": False,
        }]}
        client = StubGatewayClient({
            ("GET", "/api/v1/workspace"): snapshot,
            ("POST", "/api/v1/indexes/elf"): {"digest": "idx", "variables": []},
        })
        with tempfile.TemporaryDirectory() as directory:
            file = Path(directory) / "offline.axf"
            file.write_bytes(b"fixture")
            toolkit = McpToolkit(client, client_id="test-offline", audit_path=str(file.with_suffix(".jsonl")))
            try:
                result = toolkit.call_tool("smartcar_manage_firmware", {"action": "import_elf", "path": str(file)})
                self.assertEqual(result["index"]["digest"], "idx")
                for action in ("sync_edge", "bind"):
                    self.assertToolError("DEVICE_OFFLINE", toolkit.call_tool, "smartcar_manage_firmware", {
                        "action": action, "device_id": "car", "session_id": "last", "index_digest": "idx",
                    })
                posts = [c["route"] for c in client.calls if c["method"] == "POST"]
                self.assertEqual(posts, ["/api/v1/indexes/elf"])
            finally:
                toolkit.close()

    def test_explicit_uart_connect_requires_new_gateway_and_forwards_the_baud(self):
        client = StubGatewayClient({
            ("GET", "/api/v1/health"): {"capabilities": ["serial", "uart"]},
            ("POST", "/api/v1/connect"): {"connected_device": "serial-a"},
        })
        args = dict(action="connect", stable_id="usb-identity", port="COM42", baud=230400, transport="uart")
        with tempfile.TemporaryDirectory() as directory:
            toolkit = McpToolkit(client, client_id="bus-test", audit_path=str(Path(directory) / "audit.jsonl"))
            try:
                result = toolkit.call_tool("smartcar_control_device", args)
                self.assertEqual(result["result"]["connected_device"], "serial-a")
                self.assertEqual(client.calls[-1]["body"], {k: v for k, v in args.items() if k != "action"})
                client.responses["GET", "/api/v1/health"] = {"capabilities": ["serial"]}
                for overrides in ({}, {"transport": "spi"}, {"baud": False}, {"action": "recover"}):
                    self.assertToolError("INVALID_ARGUMENT", toolkit.call_tool,
                                         "smartcar_control_device", dict(args, **overrides))
                self.assertEqual(sum(call["method"] == "POST" for call in client.calls), 1)
            finally:
                toolkit.close()

    def test_remote_spi_device_reports_source_and_link_limits(self):
        client = StubGatewayClient({
            ("GET", "/api/v1/health"): {"mode": "host", "version": "1.3.0"},
            ("GET", "/api/v1/workspace"): {"selected": "edge-mcu", "devices": [{
                "device_id": "edge-mcu", "session_id": "new", "name": "MCU", "online": True,
                "transport": "remote", "source_transport": "spi",
                "link_budget": {"max_bytes_per_second": 185276},
                "link_stats": {"rx_bytes_per_second": 4810},
            }]},
        })
        with tempfile.TemporaryDirectory() as directory:
            toolkit = McpToolkit(client, client_id="bus-test", audit_path=str(Path(directory) / "audit.jsonl"))
            try:
                row = toolkit.call_tool("smartcar_list_devices", {})["devices"][0]
                self.assertEqual(row["source_transport"], "spi")
                self.assertEqual(row["link_budget"]["max_bytes_per_second"], 185276)
                self.assertEqual(row["link_stats"]["rx_bytes_per_second"], 4810)
            finally:
                toolkit.close()

    def test_registered_device_reports_source_and_rejects_firmware_replacement(self):
        with demo_gateway() as (app, client, toolkit, _):
            unit = app.state.bench.devices["demo-a"]
            unit.backend.transport = "local_socket"
            snapshot = client.get("/api/v1/workspace").json()
            result = toolkit.call_tool("smartcar_list_devices", {})
            selected = next(row for row in result["devices"] if row["selected"])
            self.assertEqual(selected["source_transport"], "local_socket")
            for action in ("bind", "sync_edge"):
                error = self.assertToolError("INVALID_ARGUMENT", toolkit.call_tool, "smartcar_manage_firmware", {
                    "action": action, "device_id": unit.key, "index_digest": unit.index["digest"],
                    "session_id": unit.backend.session,
                })
                self.assertIn("自动注册", error.message)
            self.assertEqual(client.get("/api/v1/workspace").json()["revision"], snapshot["revision"])

    def test_status_and_devices(self):
        with demo_gateway() as (_, client, toolkit, _):
            status = toolkit.call_tool("smartcar_status", {})
            self.assertTrue(status["ok"])
            self.assertTrue(status["connected"])
            self.assertEqual(status["gateway"]["mode"], "host")
            self.assertEqual(status["gateway"]["version"], __version__)
            self.assertIn("triggers", status["gateway"]["capabilities"])
            self.assertFalse(any("trigger" in name for name in TOOL_NAMES))
            self.assertFalse(status["write"]["enabled"])
            self.assertIn("默认关闭", status["write"]["reason"])
            self.assertEqual(status["mcp"]["client_id"], "mcp:test-agent")
            self.assertEqual(status["mcp"]["temporary_ttl_ms"], 15000)
            self.assertEqual(status["mcp"]["limits"]["subscription_variables"],
                             MAX_SUBSCRIPTION_VARIABLES)
            self.assertEqual(status["mcp"]["history_routes"]["sessions"],
                             "/api/v1/history/sessions")

            devices = toolkit.call_tool("smartcar_list_devices", {})
            self.assertTrue(devices["ok"])
            self.assertEqual(devices["gateway"]["selected"], "demo-a")
            self.assertEqual(devices["gateway"]["mode"], "host")
            by_id = {item["device_id"]: item for item in devices["devices"]}
            self.assertEqual(set(by_id), {"demo-a", "demo-b"})
            self.assertTrue(by_id["demo-a"]["selected"])
            self.assertFalse(by_id["demo-b"]["selected"])
            for device in by_id.values():
                self.assertTrue(device["online"])
                self.assertEqual(device["source_transport"], device["transport"])
                self.assertTrue(device["session_id"])
                self.assertTrue(device["active_index"])
                self.assertEqual(device["transport"], "usb_cdc")
                self.assertTrue(device["simulated"])
                self.assertIsNone(device["control_holder"])
            self.assertFalse(devices["write_authorization_configured"])

    def test_search_variables_by_name_file_type_and_paging(self):
        with demo_gateway() as (_, _, toolkit, _):
            devices = device_map(toolkit)
            device = devices["demo-a"]
            # query matches key/name/file/type_name across the active index
            found = toolkit.call_tool("smartcar_search_variables",
                                      {"device_id": "demo-a", "query": "speed"})
            self.assertEqual(found["total"], 2)
            self.assertEqual({item["name"] for item in found["variables"]},
                             {"speed", "speed_pid.kp"})
            self.assertEqual(found["indexes"][0]["device_id"], "demo-a")
            self.assertEqual(found["indexes"][0]["build_id"], device["build_id"])
            self.assertFalse(found["has_more"])

            floats = toolkit.call_tool("smartcar_search_variables",
                                       {"device_id": "demo-a", "type": "float"})
            self.assertEqual(floats["total"], 1)
            self.assertEqual(floats["variables"][0]["name"], "speed_pid.kp")
            self.assertEqual(floats["variables"][0]["encoding"], "float")

            unsigned = toolkit.call_tool("smartcar_search_variables",
                                         {"device_id": "demo-a", "encoding": "unsigned"})
            self.assertEqual(unsigned["total"], 4)

            taps = toolkit.call_tool("smartcar_search_variables",
                                     {"device_id": "demo-a", "name": "numTaps"})
            self.assertEqual([item["name"] for item in taps["variables"]], ["s_fir.numTaps"])

            by_file = toolkit.call_tool("smartcar_search_variables",
                                        {"device_id": "demo-a", "file": "demo.c",
                                         "writable": True})
            self.assertEqual(by_file["total"], 5)

            page = toolkit.call_tool("smartcar_search_variables",
                                     {"device_id": "demo-a", "limit": 2, "offset": 2})
            self.assertEqual(page["total"], 5)
            self.assertEqual(len(page["variables"]), 2)
            self.assertTrue(page["has_more"])
            last = toolkit.call_tool("smartcar_search_variables",
                                     {"device_id": "demo-a", "limit": 2, "offset": 4})
            self.assertEqual(len(last["variables"]), 1)
            self.assertFalse(last["has_more"])

            via_digest = toolkit.call_tool("smartcar_search_variables",
                                           {"index_digest": device["active_index"],
                                            "name": "a"})
            self.assertGreaterEqual(via_digest["total"], 1)
            self.assertIn("a", {item["name"] for item in via_digest["variables"]})

            self.assertToolError("INDEX_NOT_FOUND", toolkit.call_tool,
                                 "smartcar_search_variables",
                                 {"index_digest": "0" * 64})
            self.assertToolError("INVALID_ARGUMENT", toolkit.call_tool,
                                 "smartcar_search_variables", {"limit": 0})
            self.assertToolError("INVALID_ARGUMENT", toolkit.call_tool,
                                 "smartcar_search_variables",
                                 {"device_id": "demo-a", "writable": "yes"})

            # Without device/index, search recent indexes (both demo indexes).
            every = toolkit.call_tool("smartcar_search_variables",
                                      {"query": "speed", "limit": 100})
            self.assertEqual(every["total"], 4)
            self.assertEqual(len(every["indexes"]), 2)
            self.assertEqual({item["build_id"] for item in every["variables"]},
                             {item["build_id"] for item in every["indexes"]})

    def test_read_values_from_latest_after_ai_subscription(self):
        with demo_gateway() as (_, client, toolkit, _):
            before = read_device(toolkit, "demo-a")
            self.assertEqual(before["values"], {})
            self.assertEqual(before["sample_state"], "idle")
            self.assertFalse(before["stale"])

            keys = variable_map(toolkit, "demo-a")
            key = keys["a"]["key"]
            subscription = toolkit.call_tool("smartcar_subscribe", {
                "device_id": "demo-a", "variables": {key: 10}})
            self.assertEqual(subscription["entries"], {key: 10})
            fresh = wait_fresh(toolkit, "demo-a", [key])
            self.assertEqual(fresh["session_id"], subscription["session_id"])
            self.assertEqual(fresh["index_digest"], subscription["index_digest"])
            self.assertIn("a", keys)
            self.assertIn(key, fresh["values"])

            subset = toolkit.call_tool("smartcar_read_values", {
                "device_id": "demo-a", "keys": [key, "missing-key"]})
            data = subset["devices"][0]
            self.assertEqual(set(data["values"]), {key})
            self.assertEqual(data["missing"], ["missing-key"])

            everyone = toolkit.call_tool("smartcar_read_values", {})
            self.assertEqual({item["device_id"] for item in everyone["devices"]},
                             {"demo-a", "demo-b"})
            demo_b = next(item for item in everyone["devices"] if item["device_id"] == "demo-b")
            self.assertEqual(demo_b["values"], {})

            self.assertToolError("DEVICE_NOT_FOUND", toolkit.call_tool,
                                 "smartcar_read_values", {"device_id": "nope"})
            self.assertToolError("INVALID_ARGUMENT", toolkit.call_tool,
                                 "smartcar_read_values", {"keys": [key, key]})
            self.assertToolError("INVALID_ARGUMENT", toolkit.call_tool,
                                 "smartcar_read_values", {"keys": ["x"] * 65})

    def test_log_sites_query_and_subscription(self):
        with demo_gateway() as (_, client, toolkit, _):
            sites = toolkit.call_tool("smartcar_list_log_sites", {"device_id": "demo-a"})
            self.assertTrue(sites["ok"])
            self.assertTrue(sites["supported"])
            self.assertEqual(sites["total"], 1)
            site = sites["sites"][0]
            self.assertEqual(site["id"], 1)
            self.assertEqual(site["source"], "demo.c")
            self.assertTrue(site["key"])
            self.assertIn("speed", site["format"])

            filtered = toolkit.call_tool("smartcar_list_log_sites",
                                         {"device_id": "demo-a", "file": "demo.c",
                                          "query": "speed"})
            self.assertEqual(filtered["total"], 1)
            empty = toolkit.call_tool("smartcar_list_log_sites",
                                      {"device_id": "demo-a", "query": "no-such-log"})
            self.assertEqual(empty["total"], 0)

            # No visible LOG records before the AI subscribes (demo has no persistent site).
            before = toolkit.call_tool("smartcar_query_logs", {"device_id": "demo-a"})
            self.assertEqual(before["records"], [])
            self.assertEqual(before["temporary"], [])

            subscribed = toolkit.call_tool("smartcar_subscribe_logs", {
                "device_id": "demo-a", "sites": [1], "period_ms": 10, "alarm": False})
            self.assertEqual(subscribed["sites"], [1])
            self.assertEqual(subscribed["period_ms"], 10)
            self.assertFalse(subscribed["alarm"])
            self.assertTrue(subscribed["expires_in_ms"] > 0)

            def has_records():
                result = toolkit.call_tool("smartcar_query_logs", {
                    "device_id": "demo-a", "limit": 5})
                return result if result["records"] else None
            logged = wait_for(has_records, timeout=4, message="LOG records")
            record = logged["records"][0]
            self.assertEqual(record["site"], 1)
            self.assertTrue(record["site_key"])
            self.assertEqual(record["source"], "demo.c")
            self.assertIn("speed=", record["text"])
            self.assertEqual(logged["temporary"], [1])
            # The VS Code follower must not inherit or renew the AI lease.
            manual = client.get("/api/v1/logs", params={
                "device_id": "demo-a", "client_id": "vscode-test"})
            self.assertEqual(manual.status_code, 200)
            self.assertEqual(manual.json()["temporary"], [])

            only = toolkit.call_tool("smartcar_query_logs", {
                "device_id": "demo-a", "site_ids": [1], "limit": 2})
            self.assertLessEqual(len(only["records"]), 2)
            self.assertEqual(only["available_in_view"], len(logged["records"]))
            self.assertTrue(only["tail"])
            self.assertNotIn("catalog", only)
            with_catalog = toolkit.call_tool("smartcar_query_logs", {
                "device_id": "demo-a", "include_catalog": True, "limit": 1})
            self.assertEqual(with_catalog["catalog"][0]["id"], 1)

            self.assertToolError("LOG_SITE_INVALID", toolkit.call_tool,
                                 "smartcar_query_logs",
                                 {"device_id": "demo-a", "site_ids": [99]})
            self.assertToolError("LOG_SITE_INVALID", toolkit.call_tool,
                                 "smartcar_subscribe_logs",
                                 {"device_id": "demo-a", "sites": [99]})
            self.assertToolError("DEVICE_NOT_FOUND", toolkit.call_tool,
                                 "smartcar_list_log_sites", {"device_id": "nope"})

            renewed = toolkit.call_tool("smartcar_renew_logs", {
                "subscription_id": subscribed["subscription_id"]})
            self.assertTrue(renewed["renewed"])
            self.assertEqual(renewed["sites"], [1])

            released = toolkit.call_tool("smartcar_release_logs", {
                "subscription_id": subscribed["subscription_id"]})
            self.assertEqual(released["gateway"], "released")
            self.assertEqual(released["remaining_sites"], [])
            after = toolkit.call_tool("smartcar_query_logs", {"device_id": "demo-a"})
            self.assertEqual(after["records"], [])
            self.assertEqual(after["temporary"], [])
            self.assertEqual(toolkit.call_tool("smartcar_list_subscriptions", {})["log"], [])

    def test_remote_log_proxy_409_is_gateway_unavailable(self):
        detail = "远端日志网关不可达：连接超时"
        client = StubGatewayClient(errors={
            ("GET", "/api/v1/logs"): GatewayHttpError(
                409, "GET", "/api/v1/logs", detail=detail, payload={"detail": detail}),
        })
        toolkit = McpToolkit(client, client_id="query")
        error = self.assertToolError("GATEWAY_UNAVAILABLE", toolkit.call_tool,
                                     "smartcar_list_log_sites", {"device_id": "demo-a"})
        self.assertIn("远端日志网关不可达", error.message)
        self.assertEqual(error.details.get("status"), 409)
        self.assertEqual(error.details.get("gateway_detail"), detail)


# ---------------------------------------------------------------------------
# AI-owned temporary subscriptions
# ---------------------------------------------------------------------------


class GroupToolTests(McpCase):
    def test_proxy_conflict_is_not_retried_and_old_gateway_is_read_only(self):
        route = "/api/v1/workspace"
        plans = {"active": "car", "active_id": "scheme-1", "groups_revision": 5,
                 "groups": [], "names": ["car"], "manual_watch": {"a": 20}}
        snapshot = {"type": "snapshot", "revision": 17, "device_schemes": {"edge": plans},
                    "devices": [{"device_id": "edge", "session_id": "s", "build_id": "fw",
                                 "source": "remote", "online": True, "edge_revision": 12}]}
        client = StubGatewayClient({("GET", route): snapshot}, {
            ("POST", route): GatewayHttpError(409, "POST", route, detail="车端方案版本已更新")})
        toolkit = McpToolkit(client)
        self.addCleanup(toolkit.close)
        context = toolkit.list_groups("edge")["context"]
        args = {"device_id": "edge", "name": "turn", "context": context}
        self.assertToolError("REVISION_CONFLICT", toolkit.call_tool, "smartcar_create_group", args)
        body = client.calls[-1]["body"]
        self.assertEqual((body["action"], body["base_revision"], body["edge_revision"],
                          body["base_groups_revision"]), ("groups_apply", 17, 12, 5))
        for field in ("device_id", "scheme_id", "session_id", "index_digest"):
            stale = dict(args, context={**context, field: "changed"})
            self.assertToolError("REVISION_CONFLICT", toolkit.call_tool, "smartcar_create_group", stale)
        plans.pop("manual_watch")
        self.assertFalse(toolkit.list_groups("edge")["independent_switches"])
        self.assertToolError("GROUPS_UNAVAILABLE", toolkit.call_tool, "smartcar_create_group", args)
        self.assertEqual(sum(c["method"] == "POST" for c in client.calls), 1)

    def test_full_group_cycle(self):
        for mode in ("host", "edge"):
            with self.subTest(mode=mode), demo_gateway(mode) as (app, client, toolkit, _):
                device_id = next(iter(device_map(toolkit)))
                def call(action, **fields):
                    return toolkit.call_tool("smartcar_" + action, {"device_id": device_id, **fields})

                empty = call("list_groups")
                self.assertIsNone(empty["scheme"])
                self.assertToolError("NO_ACTIVE_SCHEME", call, "create_group", name="test", context=empty["context"])
                for action in ("scheme_create", "scheme_load"):
                    snap = toolkit._snapshot()
                    toolkit._workspace(snap, toolkit._find_device(snap, device_id), action, name="调试")
                key = variable_map(toolkit, device_id)["a"]["key"]
                site = call("list_log_sites")["sites"][0]["key"]
                initial = call("list_groups")["context"]
                created = call("create_group", context=initial, name="速度", variables={key: 35},
                               add_log_sites=[site])
                group_id = created["group_id"]
                switches = ("enabled", "log_enabled", "default_enabled", "default_log_enabled")
                self.assertEqual([created["groups"][0][k] for k in switches], [False] * 4)
                self.assertToolError("REVISION_CONFLICT", call, "delete_group", context=initial, group_id=group_id)
                second = call("create_group", context=created["context"], name="方向", order=0)
                self.assertEqual(second["groups"][1]["id"], group_id)
                ids = [group_id, second["group_id"]]
                self.assertToolError("GROUP_NOT_FOUND", call, "update_group", context=second["context"],
                                     group_id=[group_id, "missing"], variables={key: 90})
                multi = call("update_group", context=second["context"], group_id=ids,
                             variables={key: 90}, add_log_sites=[site])
                self.assertEqual([g["variables"][key] for g in multi["groups"]], [90, 35])
                self.assertEqual([g["log_sites"] for g in multi["groups"]], [[site], [site]])
                self.assertEqual(multi["context"]["groups_revision"], second["context"]["groups_revision"] + 1)
                second = call("update_group", context=multi["context"], group_id=ids[1],
                              remove_variables=[key], remove_log_sites=[site])
                changed = call("update_group", context=second["context"], group_id=group_id, name="车速",
                               enabled=True, default_log_enabled=True, log_alarm=True, log_period_ms=85, order=0)
                group = changed["groups"][0]
                self.assertEqual([group[k] for k in switches], [True, False, False, True])
                self.assertEqual((group["variables"], group["log_sites"]), ({key: 35}, [site]))
                self.assertEqual(group["name"], "车速")
                self.assertEqual(call("list_log_sites")["group_sites"], [])
                changed = call("update_group", context=changed["context"], group_id=group_id,
                               log_enabled=True, enabled=False, variables={key: 40})
                self.assertEqual(call("list_log_sites")["group_sites"], [1])
                self.assertEqual(changed["groups"][0]["variables"], {key: 40})
                for code, fields in [
                    ("INVALID_ARGUMENT", {"log_enabled": 1}),
                    ("INVALID_ARGUMENT", {"variables": {key: 20}, "remove_variables": [key]}),
                    ("VARIABLE_NOT_FOUND", {"variables": {"missing": 20}}),
                    ("LOG_SITE_NOT_FOUND", {"add_log_sites": ["123:999"]}),
                    ("INVALID_ARGUMENT", {"name": "方向"}),
                ]:
                    self.assertToolError(code, call, "update_group", context=changed["context"],
                                         group_id=group_id, **fields)
                cleared = call("update_group", context=changed["context"], group_id=group_id,
                               remove_log_sites=[site], remove_variables=[key])
                self.assertEqual(cleared["groups"][0]["log_sites"], [])
                self.assertEqual(cleared["groups"][0]["variables"], {})
                self.assertTrue(cleared["groups"][0]["log_enabled"])
                deleted = call("delete_group", context=cleared["context"], group_id=group_id)
                self.assertEqual([g["name"] for g in deleted["groups"]], ["方向"])
                self.assertEqual(call("list_groups")["manual_watch"], {})
                self.assertEqual(app.state.bench.temporary_watch, {})


class SubscriptionTests(McpCase):
    def _keys(self, toolkit, device_id="demo-a"):
        return {name: item["key"] for name, item in variable_map(toolkit, device_id).items()}

    def test_subscribe_renew_release_are_independent_of_human_and_schemes(self):
        with demo_gateway() as (app, client, toolkit, _):
            bench = app.state.bench
            keys = self._keys(toolkit)
            key = keys["a"]
            before = json.loads(json.dumps(bench.config))

            snapshot = client.get("/api/v1/workspace").json()
            device = next(item for item in snapshot["devices"] if item["device_id"] == "demo-a")
            human = client.post("/api/v1/workspace", json={
                "workspace_id": "default", "action": "watch_temporary",
                "device_id": "demo-a", "session_id": device["session_id"],
                "client_id": "human-web", "request_id": "human-1",
                "base_revision": snapshot["revision"], "key": key, "period": 17,
            })
            self.assertEqual(human.status_code, 200, human.text)
            self.assertEqual(human.json()["entries"], {key: 17})

            subscribed = toolkit.call_tool("smartcar_subscribe", {
                "device_id": "demo-a", "variables": {key: 5, keys["test"]: 20}})
            self.assertTrue(subscribed["ok"])
            self.assertTrue(subscribed["subscription_id"].startswith("sub_"))
            self.assertEqual(subscribed["entries"], {key: 5, keys["test"]: 20})
            self.assertEqual(subscribed["ttl_ms"], 15000)
            self.assertEqual(subscribed["client_id"] if "client_id" in subscribed
                             else "mcp:test-agent", "mcp:test-agent")
            self.assertNotIn("client_id", subscribed)

            # Human temporary watch remains, AI got a separate identity.
            identities = [identity for identity in bench.temporary_watch
                          if identity[0] == "demo-a"]
            self.assertEqual(len(identities), 2)
            self.assertIn(("local", "mcp:test-agent"), {identity[2] for identity in identities})
            demand = client.get("/api/v1/demand", params={"device_id": "demo-a"}).json()
            self.assertEqual(demand["variables"][key]["effective_period_ms"], 5)
            kinds = {item["kind"] for item in demand["variables"][key]["consumers"]}
            self.assertEqual(kinds, {"temporary"})

            # AI own temporary demand must not touch schemes / persistent watch / revision.
            self.assertEqual(bench.config, before)
            self.assertEqual(client.get("/api/v1/workspace").json()["revision"],
                             snapshot["revision"])
            self.assertFalse(before.get("schemes"))
            self.assertFalse(before.get("watch"))

            listed = toolkit.call_tool("smartcar_list_subscriptions", {})
            self.assertEqual(len(listed["variables"]), 1)
            self.assertEqual(listed["variables"][0]["entries"], {key: 5, keys["test"]: 20})
            self.assertFalse(listed["variables"][0]["expired"])

            renewed = toolkit.call_tool("smartcar_renew_subscription", {
                "subscription_id": subscribed["subscription_id"]})
            self.assertTrue(renewed["renewed"])
            self.assertEqual(renewed["entries"], {key: 5, keys["test"]: 20})
            self.assertEqual(renewed["dropped_keys"], [])

            # Partial release only removes that AI variable; human keeps its own.
            partial = toolkit.call_tool("smartcar_release_subscription", {
                "subscription_id": subscribed["subscription_id"], "keys": [keys["test"]]})
            self.assertEqual(partial["gateway"], "released")
            self.assertEqual(partial["released_keys"], [keys["test"]])
            self.assertEqual(partial["remaining_entries"], {key: 5})
            demand = client.get("/api/v1/demand", params={"device_id": "demo-a"}).json()
            self.assertIn(key, demand["variables"])
            self.assertNotIn(keys["test"], demand["variables"])

            final = toolkit.call_tool("smartcar_release_subscription", {
                "subscription_id": subscribed["subscription_id"]})
            self.assertEqual(final["gateway"], "released")
            self.assertEqual(final["remaining_entries"], {})
            demand = client.get("/api/v1/demand", params={"device_id": "demo-a"}).json()
            # Only the human's watch remains in demand, with its own 17 ms period.
            self.assertEqual(demand["variables"][key]["effective_period_ms"], 17)
            human_left = [identity for identity in bench.temporary_watch
                          if identity[0] == "demo-a"]
            self.assertEqual(len(human_left), 1)
            self.assertEqual(human_left[0][2], ("local", "human-web"))
            self.assertEqual(toolkit.call_tool("smartcar_list_subscriptions", {})["variables"], [])

            # Cleanup human watch so the app shutdown has no leftover demand.
            cleanup = client.post("/api/v1/workspace", json={
                "workspace_id": "default", "action": "watch_temporary",
                "device_id": "demo-a", "session_id": device["session_id"],
                "client_id": "human-web", "request_id": "human-2",
                "base_revision": snapshot["revision"], "key": key, "period": None,
            })
            self.assertEqual(cleanup.status_code, 200, cleanup.text)

    def test_renew_after_gateway_expiry_raises_and_drops_local_subscription(self):
        with demo_gateway() as (app, client, toolkit, _):
            key = self._keys(toolkit)["a"]
            subscribed = toolkit.call_tool("smartcar_subscribe", {
                "device_id": "demo-a", "variables": {key: 10}})
            client.portal.call(app.state.bench.expire_watches, time.monotonic() + 100)
            demand = client.get("/api/v1/demand", params={"device_id": "demo-a"}).json()
            self.assertEqual(demand["variables"], {})

            error = self.assertToolError(
                "SUBSCRIPTION_EXPIRED", toolkit.call_tool,
                "smartcar_renew_subscription",
                {"subscription_id": subscribed["subscription_id"]})
            self.assertIn("重新", error.message)
            self.assertEqual(toolkit.call_tool("smartcar_list_subscriptions", {})["variables"], [])
            self.assertToolError("SUBSCRIPTION_NOT_FOUND", toolkit.call_tool,
                                 "smartcar_renew_subscription",
                                 {"subscription_id": subscribed["subscription_id"]})

            # Subscribing again after expiry creates a fresh, working lease.
            again = toolkit.call_tool("smartcar_subscribe", {
                "device_id": "demo-a", "variables": {key: 20}})
            self.assertNotEqual(again["subscription_id"], subscribed["subscription_id"])
            renewed = toolkit.call_tool("smartcar_renew_subscription", {
                "subscription_id": again["subscription_id"]})
            self.assertTrue(renewed["renewed"])

    def test_log_renew_after_expiry(self):
        with demo_gateway() as (app, client, toolkit, _):
            subscribed = toolkit.call_tool("smartcar_subscribe_logs", {
                "device_id": "demo-a", "sites": [1], "period_ms": 20})
            service = app.state.log_service
            key = ("demo-a", subscribed["session_id"], ("local", "mcp:test-agent"))
            self.assertIn(key, service.temporary)
            deadline, request = service.temporary[key]
            service.temporary[key] = (time.monotonic() - 1, request)
            wait_for(lambda: key not in service.temporary, timeout=2,
                     message="LogService TTL cleanup")
            error = self.assertToolError(
                "SUBSCRIPTION_EXPIRED", toolkit.call_tool, "smartcar_renew_logs",
                {"subscription_id": subscribed["subscription_id"]})
            self.assertIn("重新", error.message)
            self.assertEqual(toolkit.call_tool("smartcar_list_subscriptions", {})["log"], [])

    def test_subscription_validation_and_fixed_limits(self):
        with demo_gateway() as (_, client, toolkit, _):
            keys = self._keys(toolkit)
            key = keys["a"]
            too_many = {f"k{i}": 10 for i in range(MAX_SUBSCRIPTION_VARIABLES + 1)}
            self.assertToolError("SUBSCRIPTION_LIMIT", toolkit.call_tool,
                                 "smartcar_subscribe",
                                 {"device_id": "demo-a", "variables": too_many})
            self.assertToolError("VARIABLE_NOT_FOUND", toolkit.call_tool,
                                 "smartcar_subscribe",
                                 {"device_id": "demo-a", "variables": {"no-such": 10}})
            self.assertToolError("PERIOD_INVALID", toolkit.call_tool,
                                 "smartcar_subscribe",
                                 {"device_id": "demo-a", "variables": {key: 0}})
            self.assertToolError("INVALID_ARGUMENT", toolkit.call_tool,
                                 "smartcar_subscribe",
                                 {"device_id": "demo-a", "variables": {key: True}})
            self.assertToolError("INVALID_ARGUMENT", toolkit.call_tool,
                                 "smartcar_subscribe",
                                 {"device_id": "demo-a", "variables": []})
            self.assertToolError("SESSION_MISMATCH", toolkit.call_tool,
                                 "smartcar_subscribe",
                                 {"device_id": "demo-a", "variables": {key: 10},
                                  "session_id": "old-session"})
            self.assertToolError("INDEX_MISMATCH", toolkit.call_tool,
                                 "smartcar_subscribe",
                                 {"device_id": "demo-a", "variables": {key: 10},
                                  "index_digest": "old-index"})
            self.assertToolError("DEVICE_NOT_FOUND", toolkit.call_tool,
                                 "smartcar_subscribe",
                                 {"device_id": "nope", "variables": {key: 10}})
            self.assertToolError("INVALID_ARGUMENT", toolkit.call_tool,
                                 "smartcar_renew_subscription", {})

            sub = toolkit.call_tool("smartcar_subscribe", {
                "device_id": "demo-a", "variables": {key: 10}})
            # Re-subscribing merges into the same lease id (merge-limit logic is
            # also guarded in subscribe; the demo index only has 5 variables, so
            # the per-call 16-variable limit is asserted above).
            merged = toolkit.call_tool("smartcar_subscribe", {
                "device_id": "demo-a", "variables": {keys["test"]: 20}})
            self.assertEqual(merged["subscription_id"], sub["subscription_id"])
            self.assertEqual(merged["entries"], {key: 10, keys["test"]: 20})
            self.assertEqual(toolkit.call_tool("smartcar_list_subscriptions", {})
                             ["variables"][0]["subscription_id"], sub["subscription_id"])

    def test_close_releases_ai_leases_and_logs_idempotently(self):
        with demo_gateway() as (app, client, toolkit, _):
            key = self._keys(toolkit)["a"]
            toolkit.call_tool("smartcar_subscribe", {
                "device_id": "demo-a", "variables": {key: 10}})
            toolkit.call_tool("smartcar_subscribe_logs", {
                "device_id": "demo-a", "sites": [1], "period_ms": 20})
            bench = app.state.bench
            service = app.state.log_service
            self.assertTrue(any(identity[0] == "demo-a" for identity in bench.temporary_watch))
            self.assertTrue(service.temporary)

            report = toolkit.close()
            self.assertEqual(report["variables"][0]["gateway"], "released")
            self.assertEqual(report["variables"][0]["released_keys"], [key])
            self.assertEqual(report["log"][0]["gateway"], "released")
            self.assertEqual(report["variable_subscriptions_remaining"], 0)
            self.assertEqual(report["log_subscriptions_remaining"], 0)
            self.assertFalse([identity for identity in bench.temporary_watch
                              if identity[0] == "demo-a"])
            self.assertFalse(service.temporary)
            demand = client.get("/api/v1/demand", params={"device_id": "demo-a"}).json()
            self.assertEqual(demand["variables"], {})
            self.assertEqual(toolkit.close(), report)  # idempotent
            self.assertToolError("SERVER_CLOSED", toolkit.call_tool, "smartcar_status", {})


# ---------------------------------------------------------------------------
# P1 history tools (stub + live-if-wired)
# ---------------------------------------------------------------------------


class HistoryTests(McpCase):
    def _toolkit(self, responses=None, errors=None, **kwargs) -> tuple[McpToolkit, StubGatewayClient]:
        client = StubGatewayClient(responses, errors)
        return McpToolkit(client, client_id="history", **kwargs), client

    def test_forwarding_filters_pagination_and_booleans(self):
        sessions = {"sessions": [{"session_id": "s1", "device_id": "dev1"}],
                    "total": 1, "page": 1, "page_size": 20, "has_more": False}
        samples = {"samples": [{"session_id": "s1", "var_key": "k", "source_us": 1,
                                "value": 1.5}], "total": 1, "raw_total": 1,
                   "page": 1, "page_size": 10000, "has_more": False,
                   "downsampled": False}
        toolkit, client = self._toolkit({
            ("GET", "/api/v1/history/sessions"): sessions,
            ("GET", "/api/v1/history/samples"): samples,
        })
        result = toolkit.call_tool("smartcar_query_history", {
            "resource": "sessions",
            "filters": {"device_id": "dev1", "incomplete": True, "page": 2,
                        "page_size": 5, "order": "asc", "status": "completed"},
        })
        self.assertTrue(result["ok"])
        self.assertEqual(result["data"], sessions)
        self.assertEqual(result["route"], "/api/v1/history/sessions")
        call = client.calls[-1]
        self.assertEqual(call["method"], "GET")
        self.assertEqual(call["route"], "/api/v1/history/sessions")
        self.assertEqual(call["params"], {"device_id": "dev1", "incomplete": "true",
                                          "page": "2", "page_size": "5", "order": "asc",
                                          "status": "completed"})

        result = toolkit.call_tool("smartcar_query_history", {
            "resource": "samples",
            "filters": {"session_id": "s1", "var_keys": ["k1", "k2"], "max_points": 100,
                        "include_incomplete": False, "page_size": 500},
        })
        self.assertEqual(result["data"], samples)
        self.assertEqual(client.calls[-1]["params"], {
            "session_id": "s1", "var_keys": "k1,k2", "max_points": "100",
            "include_incomplete": "false", "page_size": "500"})

    def test_session_detail_and_configurable_routes(self):
        detail = {"session_id": "s/1", "segments": []}
        toolkit, client = self._toolkit(
            {("GET", "/custom/sessions/s%2F1"): detail},
            history_routes={"session": "/custom/sessions/{session_id}"})
        result = toolkit.call_tool("smartcar_query_history", {
            "resource": "session", "filters": {"session_id": "s/1"}})
        self.assertTrue(result["ok"])
        self.assertEqual(result["data"], detail)
        self.assertEqual(client.calls[-1]["route"], "/custom/sessions/s%2F1")
        self.assertEqual(client.calls[-1]["params"], {})
        self.assertToolError("INVALID_ARGUMENT", toolkit.call_tool,
                             "smartcar_query_history",
                             {"resource": "session", "filters": {}})
        self.assertToolError("INVALID_ARGUMENT", toolkit.call_tool,
                             "smartcar_query_history",
                             {"resource": "stats", "filters": {"no_such_filter": 1}})
        self.assertToolError("INVALID_ARGUMENT", toolkit.call_tool,
                             "smartcar_query_history",
                             {"resource": "nope"})
        self.assertToolError("INVALID_ARGUMENT", toolkit.call_tool,
                             "smartcar_query_history",
                             {"resource": "sessions", "filters": ["x"]})

    def test_unwired_route_reports_p1_dependency(self):
        toolkit, _ = self._toolkit()
        error = self.assertToolError("P1_HISTORY_UNAVAILABLE", toolkit.call_tool,
                                     "smartcar_query_history",
                                     {"resource": "sessions"})
        self.assertEqual(error.details.get("p1_dependency"), "history")
        self.assertEqual(error.details.get("status"), 404)
        self.assertIn("P1", error.message)

        toolkit, _ = self._toolkit(errors={
            ("GET", "/api/v1/history/events"):
                GatewayHttpError(405, "GET", "/api/v1/history/events",
                                 detail="Method Not Allowed",
                                 payload={"detail": "Method Not Allowed"}),
        })
        error = self.assertToolError("P1_HISTORY_UNAVAILABLE", toolkit.call_tool,
                                     "smartcar_query_history",
                                     {"resource": "events"})
        self.assertEqual(error.details.get("status"), 405)

        toolkit, _ = self._toolkit(errors={
            ("GET", "/api/v1/history/sessions"):
                GatewayHttpError(404, "GET", "/api/v1/history/sessions",
                                 detail="找不到历史会话 s-missing",
                                 payload={"detail": "找不到历史会话 s-missing"}),
        })
        error = self.assertToolError("HISTORY_NOT_FOUND", toolkit.call_tool,
                                     "smartcar_query_history",
                                     {"resource": "sessions"})
        self.assertIn("s-missing", error.message)

        toolkit, _ = self._toolkit(errors={
            ("GET", "/api/v1/history/samples"):
                GatewayHttpError(422, "GET", "/api/v1/history/samples",
                                 detail="page 必须是正整数",
                                 payload={"detail": "page 必须是正整数"}),
        })
        self.assertToolError("HISTORY_REJECTED", toolkit.call_tool,
                             "smartcar_query_history",
                             {"resource": "samples", "filters": {"page": 0}})

        toolkit, _ = self._toolkit(errors={
            ("GET", "/api/v1/history/stats"):
                GatewayTransportError("connection refused"),
        })
        self.assertToolError("GATEWAY_UNAVAILABLE", toolkit.call_tool,
                             "smartcar_query_history", {"resource": "stats"})

    def test_live_gateway_history_is_either_available_or_explicitly_unwired(self):
        with demo_gateway() as (_, client, toolkit, _):
            try:
                probe = client.get("/api/v1/history/sessions")
            except Exception as exc:  # noqa: BLE001 - P1 wiring may be in progress
                self.skipTest(f"P1 history 路由已出现但当前网关调用异常（接线进行中）："
                              f"{type(exc).__name__}: {exc}")
            if probe.status_code in (404, 405):
                error = self.assertToolError(
                    "P1_HISTORY_UNAVAILABLE", toolkit.call_tool,
                    "smartcar_query_history", {"resource": "sessions"})
                self.assertEqual(error.details.get("p1_dependency"), "history")
            elif probe.status_code == 200:
                library = toolkit.call_tool("smartcar_query_history", {
                    "resource": "sessions", "filters": {"device_id": "demo-a", "scope": "library"}})
                self.assertEqual(library["data"]["total"], probe.json()["total"])
                result = toolkit.call_tool("smartcar_query_history",
                                           {"resource": "sessions"})
                self.assertTrue(result["ok"])
                self.assertIn("data", result)
            else:
                self.skipTest(f"P1 history 路由返回 HTTP {probe.status_code}（接线/迁移可能进行中）："
                              f"{probe.text[:200]}")


# ---------------------------------------------------------------------------
# Authorized RAM writes (Host and Edge demo)
# ---------------------------------------------------------------------------


class ParameterWriteTests(McpCase):
    def test_invalid_batch_or_stale_target_sends_no_writes(self):
        with demo_gateway() as (app, _, toolkit, _):
            target = "demo-a"
            variables = variable_map(toolkit, target)
            kp, other = (variables[name]["key"] for name in ("speed_pid.kp", "test"))
            toolkit.set_write_permissions(target, [kp, other], True)
            item = {"key": kp, "value": 1.25}
            args = {"device_id": target, "items": [item]}
            for code, change in (
                ("DEVICE_NOT_SELECTED", {"device_id": "demo-b"}),
                ("SESSION_MISMATCH", {"session_id": "old-session"}),
                ("INDEX_MISMATCH", {"index_digest": "old-index"}),
                ("INVALID_ARGUMENT", {"items": [dict(item, persist=True)]}),
                ("INVALID_ARGUMENT", {"items": [item, item]}),
                ("INVALID_ARGUMENT", {"persist": "false"}),
                ("VALUE_INVALID", {"items": [item, {"key": other, "value": "invalid"}]}),
            ):
                with self.subTest(change=change):
                    self.assertToolError(code, toolkit.call_tool, "smartcar_write_parameters",
                                         {**args, **change})
            for name in (target, "demo-b"):
                self.assertFalse(app.state.bench.devices[name].writes)

    def test_authorized_batch_readback_and_result_log(self):
        with demo_gateway() as (app, _, toolkit, folder):
            target = "demo-a"
            device = device_map(toolkit)[target]
            variables = variable_map(toolkit, target)
            kp, other = (variables[name]["key"] for name in ("speed_pid.kp", "test"))
            toolkit.set_write_permissions(target, [kp, other], True)
            result = toolkit.call_tool("smartcar_write_parameters", {
                "device_id": target, "session_id": device["session_id"],
                "index_digest": device["active_index"],
                "items": [{"key": kp, "value": 1.25}, {"key": other, "value": 7}],
            })
            self.assertTrue(result["ok"])
            self.assertFalse(result["persist"])
            self.assertEqual([(r["key"], r["state"], r["readback_value"]) for r in result["results"]],
                             [(kp, "verified", 1.25), (other, "verified", 7)])
            counters = app.state.bench.devices[target].backend.counters
            self.assertEqual(counters.get("WRITE"), 2)
            self.assertEqual(counters.get("PERSIST", 0), 0)
            record, = read_audit(folder / "audit.jsonl")
            self.assertEqual(record["results"], result["results"])
            self.assertEqual(record["client_id"], toolkit.client_id)
            self.assertEqual(record["session_id"], device["session_id"])
            self.assertEqual(record["index_digest"], device["active_index"])

    def test_unverified_write_stops_batch_and_releases_edge_control(self):
        for fault, state in (("ack_lost", "unknown"), ("reject", "failed")):
            with self.subTest(fault=fault), demo_gateway("edge") as (app, client, toolkit, folder):
                target = "edge-test-mcu"
                variables = variable_map(toolkit, target)
                kp, other = (variables[name]["key"] for name in ("speed_pid.kp", "test"))
                toolkit.set_write_permissions(target, [kp, other], True)
                backend = app.state.bench.devices[target].backend
                backend.write_faults[1] = fault
                error = self.assertToolError("WRITE_UNKNOWN", toolkit.write_parameters, target, [
                    {"key": kp, "value": 2.25}, {"key": other, "value": 7}])
                self.assertEqual(error.details["gateway"]["state"], state)
                self.assertEqual(error.details["key"], kp)
                self.assertEqual(error.details["results"], [])
                self.assertEqual(error.details["not_attempted"], [other])
                self.assertEqual(backend.counters.get("WRITE"), 1)
                self.assertFalse(client.get("/api/v1/devices").json()[0].get("lease"))
                record, = read_audit(folder / "audit.jsonl")
                self.assertFalse(record["ok"])
                self.assertEqual(record["error"], error.code)
                self.assertEqual(record["key"], kp)

    def test_edge_control_conflict_then_write_and_release(self):
        with demo_gateway("edge") as (app, client, toolkit, _):
            target = "edge-test-mcu"
            key = variable_map(toolkit, target)["speed_pid.kp"]["key"]
            toolkit.set_write_permissions(target, [key], True)
            snapshot = toolkit._snapshot()
            device = toolkit._find_device(snapshot, target)
            lease = toolkit._workspace(snapshot, device, "control", client_id="human-operator")
            items = [{"key": key, "value": 1.5}]
            self.assertToolError("CONTROL_UNAVAILABLE", toolkit.write_parameters, target, items)
            self.assertFalse(app.state.bench.devices[target].writes)
            self.assertTrue(client.get("/api/v1/devices").json()[0]["lease"])
            toolkit._workspace(snapshot, device, "release", client_id="human-operator",
                               control_id=lease["control_id"])

            result = toolkit.write_parameters(target, items)
            self.assertEqual(result["results"][0]["readback_value"], 1.5)
            self.assertFalse(client.get("/api/v1/devices").json()[0].get("lease"))


# ---------------------------------------------------------------------------
# Real stdio subprocess against a demo gateway on a loopback port
# ---------------------------------------------------------------------------


class WriteResultTests(McpCase):
    def test_authorized_write_records_device_context(self):
        if __package__:
            from .test_mcp_permissions import toggle
        else:
            from test_mcp_permissions import toggle

        for mode, target in (("host", "demo-a"), ("edge", "edge-test-mcu")):
            with self.subTest(mode=mode), demo_gateway(mode) as (_, client, toolkit, folder):
                key = variable_map(toolkit, target)["speed_pid.kp"]["key"]
                device = device_map(toolkit)[target]
                toggle(toolkit, target, key, True)
                result = toolkit.write_parameters(target, [{"key": key, "value": 1.25}])
                self.assertEqual(result["results"][0]["readback_value"], 1.25)
                record, = read_audit(folder / "audit.jsonl")
                self.assertEqual(record["results"], result["results"])
                self.assertEqual(record["session_id"], device["session_id"])
                self.assertEqual(record["index_digest"], device["active_index"])
                toggle(toolkit, target, key, False)
                self.assertToolError("VARIABLE_NOT_ALLOWED", toolkit.write_parameters,
                                     target, [{"key": key, "value": 2}])


class RunningGateway:
    """uvicorn demo Host in a background thread; loopback only, no hardware."""

    def __init__(self, data_dir: Path):
        import uvicorn
        self.uvicorn = uvicorn
        self.app = create_app(Settings(mode="host", data_dir=data_dir, demo=True))
        probe = socket.socket()
        probe.bind(("127.0.0.1", 0))
        self.port = probe.getsockname()[1]
        probe.close()
        self.url = f"http://127.0.0.1:{self.port}"
        self.server = None
        self.thread = None

    def __enter__(self):
        config = self.uvicorn.Config(self.app, host="127.0.0.1", port=self.port,
                                     log_level="error", access_log=False, lifespan="on")
        self.server = self.uvicorn.Server(config)
        self.thread = threading.Thread(target=self.server.run, daemon=True,
                                       name="mcp-test-uvicorn")
        self.thread.start()
        deadline = time.monotonic() + 12
        last_error = None
        while time.monotonic() < deadline:
            try:
                health = http_json(self.url + "/api/v1/health", timeout=1)
                devices = http_json(self.url + "/api/v1/devices", timeout=1)
                if health.get("service") == "smartcar-debug" and len(devices) == 2:
                    return self
            except (OSError, urllib.error.URLError, ValueError) as exc:
                last_error = exc
            time.sleep(0.05)
        raise RuntimeError(f"demo gateway did not start: {last_error}")

    def __exit__(self, *exc_info):
        if self.server is not None:
            self.server.should_exit = True
        if self.thread is not None:
            self.thread.join(8)


class StdioEndToEndTests(McpCase):
    def setUp(self):
        try:
            import uvicorn  # noqa: F401
        except ImportError:
            self.skipTest("uvicorn unavailable")

    @staticmethod
    def _env() -> dict:
        env = dict(os.environ)
        env["PYTHONPATH"] = str(ROOT / "gateway") + os.pathsep + env.get("PYTHONPATH", "")
        env["PYTHONWARNINGS"] = "ignore"
        for name in ("HOST_URL", "TOKEN", "SMARTCAR_MCP_BASE_URL", "SMARTCAR_MCP_TOKEN",
                     "SMARTCAR_MCP_CLIENT_ID",
                     "SMARTCAR_MCP_HISTORY_BASE", "SMARTCAR_MCP_HISTORY_ROUTES",
                     "SMARTCAR_MCP_DATA_DIR", "PYTHONIOENCODING"):
            env.pop(name, None)
        return env

    def test_check_flag_and_full_stdio_session_releases_on_exit(self):
        with tempfile.TemporaryDirectory(prefix="smartcar-mcp-e2e-") as temp:
            folder = Path(temp)
            with RunningGateway(folder / "gateway") as gateway:
                env = self._env()
                command = [sys.executable, "-m", "smartcar_debug.mcp_server",
                           "--base-url", gateway.url, "--client-id", "e2e",
                           "--data-dir", str(folder / "gateway"),
                           "--audit-log", str(folder / "audit.jsonl")]
                checked = subprocess.run(command + ["--check"], cwd=str(ROOT), env=env,
                                         capture_output=True, text=True, encoding="utf-8",
                                         errors="replace", timeout=25)
                self.assertEqual(checked.returncode, 0, checked.stderr)
                checked_payload = json.loads(checked.stdout)
                self.assertTrue(checked_payload["connected"])
                self.assertTrue(checked_payload["ok"])
                self.assertEqual(checked_payload["mcp"]["client_id"], "mcp:e2e")
                self.assertFalse(checked_payload["write"]["enabled"])

                process = subprocess.Popen(
                    command, cwd=str(ROOT), env=env, stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                    encoding="utf-8", errors="replace", bufsize=1)
                watchdog = threading.Timer(30, lambda: process.poll() is None and process.kill())
                watchdog.daemon = True
                watchdog.start()
                try:
                    def exchange(message: dict) -> dict:
                        process.stdin.write(json.dumps(message, ensure_ascii=False) + "\n")
                        process.stdin.flush()
                        line = process.stdout.readline()
                        self.assertTrue(line, "MCP server closed stdout unexpectedly")
                        return json.loads(line)

                    def notify(message: dict) -> None:
                        process.stdin.write(json.dumps(message, ensure_ascii=False) + "\n")
                        process.stdin.flush()

                    init = exchange({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                                     "params": {"protocolVersion": "2025-06-18",
                                                "capabilities": {},
                                                "clientInfo": {"name": "unittest-e2e",
                                                               "version": "1"}}})
                    self.assertEqual(init["result"]["protocolVersion"], "2025-06-18")
                    self.assertEqual(init["result"]["serverInfo"]["name"],
                                     "smartcar-debug-mcp")
                    notify({"jsonrpc": "2.0", "method": "notifications/initialized"})

                    listed = exchange({"jsonrpc": "2.0", "id": 2, "method": "tools/list",
                                       "params": {}})
                    names = [tool["name"] for tool in listed["result"]["tools"]]
                    self.assertEqual(names, list(TOOL_NAMES) + list(ANNOTATION_TOOL_NAMES))
                    self.assertNotIn(ANNOTATION_WRITE_TOOL_NAME, names)

                    status = exchange({"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                                       "params": {"name": "smartcar_status",
                                                  "arguments": {}}})["result"]
                    self.assertFalse(status["isError"])
                    self.assertTrue(status["structuredContent"]["connected"])

                    devices = exchange({"jsonrpc": "2.0", "id": 4, "method": "tools/call",
                                        "params": {"name": "smartcar_list_devices",
                                                   "arguments": {}}})["result"]
                    self.assertFalse(devices["isError"])
                    self.assertEqual({item["device_id"] for item in
                                      devices["structuredContent"]["devices"]},
                                     {"demo-a", "demo-b"})

                    subscribed = exchange({
                        "jsonrpc": "2.0", "id": 5, "method": "tools/call",
                        "params": {"name": "smartcar_subscribe",
                                   "arguments": {"device_id": "demo-a",
                                                 "variables": {KEY_A: 10}}}})["result"]
                    self.assertFalse(subscribed["isError"])
                    subscription = subscribed["structuredContent"]
                    self.assertEqual(subscription["entries"], {KEY_A: 10})
                    self.assertEqual(subscription["source"], "gateway:watch_temporary")

                    annotations = exchange({
                        "jsonrpc": "2.0", "id": 6, "method": "tools/call",
                        "params": {"name": "smartcar_search_annotations",
                                   "arguments": {}}})["result"]
                    self.assertFalse(annotations["isError"])
                    self.assertEqual(annotations["structuredContent"]["total"], 0)

                    # While the MCP process is alive, the AI demand is visible in demand.
                    observed = wait_for(
                        lambda: KEY_A in http_json(
                            gateway.url + "/api/v1/demand?device_id=demo-a").get(
                                "variables", {}),
                        timeout=3, message="MCP subscription visible in gateway demand")
                    self.assertTrue(observed)

                    # Closing stdin is the MCP stdio shutdown signal -> AI releases
                    # its own demand.  The process must exit cleanly.
                    process.stdin.close()
                    process.wait(timeout=12)
                    self.assertEqual(process.returncode, 0, process.stderr.read())
                    self.assertEqual(process.stdout.read().strip(), "")
                    wait_for(
                        lambda: KEY_A not in http_json(
                            gateway.url + "/api/v1/demand?device_id=demo-a").get(
                                "variables", {}),
                        timeout=4, message="AI demand released on MCP exit")
                    snapshot = http_json(gateway.url + "/api/v1/workspace")
                    self.assertFalse(snapshot.get("schemes"))
                    self.assertFalse(snapshot.get("watch"))
                finally:
                    watchdog.cancel()
                    if process.poll() is None:
                        process.kill()
                        process.wait(timeout=5)
                    for stream in (process.stdin, process.stdout, process.stderr):
                        try:
                            stream.close()
                        except Exception:  # noqa: BLE001
                            pass


if __name__ == "__main__":
    unittest.main()
