"""End-to-end tests for the expanded SmartCar MCP tool surface."""

from __future__ import annotations

import copy
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

import httpx
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "gateway") not in sys.path:
    sys.path.insert(0, str(ROOT / "gateway"))

from smartcar_debug.app import create_app  # noqa: E402
from smartcar_debug.mcp_tools import (  # noqa: E402
    GatewayClient,
    GatewayHttpError,
    McpToolkit,
    ToolError,
)
from smartcar_debug.remote import RemoteTransport  # noqa: E402
from smartcar_debug.settings import Settings  # noqa: E402


class TestClientGateway(GatewayClient):
    def __init__(self, client: TestClient):
        self.client = client
        self.calls = []

    def request(self, method, route, *, params=None, body=None):
        path = route.removeprefix("/api/v1/").lstrip("/")
        kwargs = {}
        if params:
            kwargs["params"] = params
        if isinstance(body, (bytes, bytearray, memoryview)):
            kwargs["content"] = bytes(body)
            kwargs["headers"] = {"content-type": "application/octet-stream"}
        elif body is not None:
            kwargs["json"] = body
        response = self.client.request(method, route, **kwargs)
        self.calls.append((method, path, copy.deepcopy(params), body))
        if response.status_code >= 400:
            try:
                payload = response.json()
            except ValueError:
                payload = None
            detail = payload.get("detail") if isinstance(payload, dict) else None
            if not isinstance(detail, str):
                detail = json.dumps(detail, ensure_ascii=False) if detail is not None else response.text
            raise GatewayHttpError(response.status_code, method, route, detail=detail, payload=payload)
        if not response.content:
            return None
        return response.json()


class RecordingGateway(GatewayClient):
    def __init__(self):
        self.calls = []
        self.index = {
            "digest": "idx", "build_id": "b" * 32, "artifact": "a" * 64,
            "variables": [{"key": "k1", "name": "speed", "writable": True, "readable": True,
                           "encoding": "unsigned", "size": 4, "address": 0x20000000,
                           "type_name": "uint32_t", "file": "main.c", "line": 1}],
        }
        self.snapshot = {
            "type": "snapshot", "revision": 7, "selected": "dev-1", "workspace_id": "default",
            "recording": {"active": False, "session_id": None, "device_id": None},
            "devices": [{"device_id": "dev-1", "name": "dev-1", "source": "local",
                         "transport": "usb_cdc", "online": True, "session_id": "sess-1",
                         "build_id": "b" * 32, "active_index": "idx", "min_period": 1,
                         "writes": {}, "edge_revision": None}],
            "device_schemes": {"dev-1": {"names": ["base"], "active": "base", "active_id": "sch-1",
                                         "groups_revision": 1, "groups": []}},
            "schemes": {"base": {"id": "sch-1", "groups": {}}},
            "mcp_allowed": {"dev-1": {"idx": {"k1": True}}},
        }
        self.health = {
            "service": "smartcar-debug", "api_version": 1, "mode": "host",
            "version": "1.0.0", "capabilities": ["workbench"],
        }

    def request(self, method, route, *, params=None, body=None):
        path = route.removeprefix("/api/v1/").lstrip("/")
        self.calls.append((method, path, copy.deepcopy(params), copy.deepcopy(body)))
        if method == "GET" and path == "health":
            return copy.deepcopy(self.health)
        if method == "GET" and path == "workspace":
            return copy.deepcopy(self.snapshot)
        if method == "GET" and path == "indexes":
            return [{"digest": "idx", "build_id": "b" * 32, "artifact": "a" * 64,
                     "source": "test"}]
        if method == "GET" and path == "indexes/idx":
            return copy.deepcopy(self.index)
        if method == "POST" and path == "indexes/elf":
            return copy.deepcopy(self.index)
        if method == "POST" and path == "indexes/edge/import":
            return copy.deepcopy(self.index)
        if method == "GET" and path == "ports":
            return [{"name": "CDC", "port": "COM9", "stable_id": "usb-9"}]
        if method == "POST" and path in {"connect", "edges"}:
            return {"snapshot": "ok", "endpoint": body.get("endpoint") if body else None}
        if method == "POST" and path.startswith("devices/") and path.endswith("/reconnect"):
            return {"device_id": "dev-1", "state": "online"}
        if method == "POST" and path == "managed/recover":
            return {"state": "online"}
        if method == "POST" and path == "history/remove-segment":
            return {"deleted": True}
        if method == "POST" and path == "history/archive":
            return {"ok": True, "device_id": "dev-1", "report": {"ok": True}}
        if method == "GET" and path == "history/storage":
            return {"segments": 0, "bytes": 0}
        if method == "GET" and path == "history/sessions":
            return {"sessions": [{"session_id": "sess-a", "device_id": "dev-1"}],
                    "total": 1, "page": 1, "page_size": 200, "has_more": False}
        if method == "GET" and path == "retention":
            return {"enabled": True, "keep": 3}
        if method == "POST" and path == "retention":
            return {"enabled": True, "keep": body.get("keep_recent_sessions", 3)}
        if method == "POST" and path == "retention/run":
            return {"enabled": True, "runs": 1}
        if method == "POST" and path == "workspace":
            action = body.get("action")
            if action == "record_start":
                self.snapshot["recording"] = {"active": True, "session_id": "rec-1",
                                              "device_id": "dev-1"}
                return copy.deepcopy(self.snapshot["recording"])
            if action == "record_stop":
                self.snapshot["recording"] = {"active": False, "session_id": "rec-1",
                                              "device_id": "dev-1"}
                return copy.deepcopy(self.snapshot["recording"])
            return copy.deepcopy(self.snapshot)
        raise GatewayHttpError(404, method, route, detail="Not Found", payload={"detail": "Not Found"})


class ExpandedMcpToolTests(unittest.TestCase):
    def test_shared_permission_covers_ram_flash_and_boot_override_removal(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as temp:
            app = create_app(Settings(mode="host", data_dir=Path(temp) / "host", demo=True))
            with TestClient(app) as client:
                gateway = TestClientGateway(client)
                kit = McpToolkit(gateway, client_id="extended")
                snapshot = client.get("/api/v1/workspace").json()
                device_id = snapshot["selected"]
                device = next(d for d in snapshot["devices"] if d["device_id"] == device_id)
                index = client.get(f"/api/v1/indexes/{device['active_index']}").json()
                key = next(v["key"] for v in index["variables"] if v["name"] == "test")

                with self.assertRaises(ToolError) as denied:
                    kit.call_tool("smartcar_write_parameters", {
                        "device_id": device_id, "items": [{"key": key, "value": 2}], "persist": True,
                    })
                self.assertEqual(denied.exception.code, "VARIABLE_NOT_ALLOWED")

                permission = kit.call_tool("smartcar_set_write_permissions", {
                    "device_id": device_id, "keys": [key], "allowed": True,
                })
                self.assertIn(key, permission["write"]["variables"])

                written = kit.call_tool("smartcar_write_parameters", {
                    "device_id": device_id, "items": [{"key": key, "value": 2}], "persist": True,
                })
                self.assertTrue(written["persist"])
                self.assertEqual(written["results"][0]["state"], "verified")
                self.assertEqual(written["results"][0]["flash"], "saved")
                self.assertEqual(written["results"][0]["flash_record"]["raw_hex"], "02")

                listed = kit.call_tool("smartcar_manage_flash", {
                    "action": "list", "device_id": device_id,
                })
                entry = next(item for item in listed["flash"]["boot_list"]["entries"]
                             if item["var_key"] == key)
                self.assertEqual(entry["raw_hex"], "02")
                removed = kit.call_tool("smartcar_manage_flash", {
                    "action": "remove", "device_id": device_id,
                    "key": key, "expected_hex": "02",
                })
                self.assertEqual(removed["result"]["state"], "removed")

                revoked = kit.call_tool("smartcar_set_write_permissions", {
                    "device_id": device_id, "keys": [key], "allowed": False,
                })
                self.assertNotIn(key, revoked["write"]["variables"])
                with self.assertRaises(ToolError) as denied_again:
                    kit.call_tool("smartcar_write_parameters", {
                        "device_id": device_id, "items": [{"key": key, "value": 3}],
                    })
                self.assertEqual(denied_again.exception.code, "VARIABLE_NOT_ALLOWED")

    def test_scheme_retention_annotation_and_csv_export_work_through_gateway(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as temp:
            root = Path(temp)
            app = create_app(Settings(mode="host", data_dir=root / "host", demo=True))
            with TestClient(app) as client:
                gateway = TestClientGateway(client)
                kit = McpToolkit(gateway, client_id="extended")
                snapshot = client.get("/api/v1/workspace").json()
                device_id = snapshot["selected"]
                device = next(d for d in snapshot["devices"] if d["device_id"] == device_id)
                index = client.get(f"/api/v1/indexes/{device['active_index']}").json()
                key = next(v["key"] for v in index["variables"] if v["name"] == "speed")

                self.assertTrue(kit.call_tool("smartcar_manage_scheme", {
                    "action": "create", "name": "mcp-plan",
                })["ok"])
                self.assertTrue(kit.call_tool("smartcar_manage_scheme", {
                    "action": "load", "name": "mcp-plan",
                })["ok"])
                self.assertTrue(kit.call_tool("smartcar_manage_scheme", {
                    "action": "plot", "key": key, "period": 20,
                })["ok"])
                self.assertTrue(kit.call_tool("smartcar_manage_scheme", {
                    "action": "favorite", "key": key, "enabled": True,
                })["ok"])
                listed = kit.call_tool("smartcar_manage_scheme", {"action": "list"})
                self.assertEqual(listed["active"], "mcp-plan")
                self.assertEqual(listed["plots"][key], 20)
                self.assertTrue(listed["favorites"][key])
                exported = kit.call_tool("smartcar_manage_scheme", {
                    "action": "export", "name": "mcp-plan",
                })
                self.assertEqual(exported["document"]["scheme"]["name"], "mcp-plan")
                self.assertTrue(kit.call_tool("smartcar_manage_scheme", {
                    "action": "copy", "name": "mcp-copy",
                })["ok"])
                self.assertTrue(kit.call_tool("smartcar_manage_scheme", {
                    "action": "delete", "name": "mcp-copy",
                })["ok"])

                retention = kit.call_tool("smartcar_manage_retention", {
                    "action": "update", "keep_recent_sessions": 2,
                    "trigger_ratio": 0.9, "target_ratio": 0.7,
                })
                self.assertEqual(retention["retention"]["keep"], 2)
                self.assertTrue(kit.call_tool("smartcar_manage_retention", {"action": "run"})["ok"])

                build_id = index["build_id"]
                created = kit.call_tool("smartcar_manage_annotation", {
                    "action": "upsert", "build_id": build_id, "var_key": key,
                    "fields": {"display_name": "车速", "unit": "cm/s", "tags": ["底盘"]},
                    "expected_revision": 0,
                })
                self.assertEqual(created["annotation"]["display_name"], "车速")
                fetched = kit.call_tool("smartcar_manage_annotation", {
                    "action": "get", "build_id": build_id, "var_key": key,
                })
                self.assertTrue(fetched["found"])
                updated = kit.call_tool("smartcar_manage_annotation", {
                    "action": "upsert", "build_id": build_id, "var_key": key,
                    "fields": {"display_name": "车速2"}, "expected_revision": 1,
                })
                self.assertEqual(updated["annotation"]["revision"], 2)
                revisions = kit.call_tool("smartcar_manage_annotation", {
                    "action": "revisions", "build_id": build_id, "var_key": key,
                })
                self.assertGreaterEqual(len(revisions["revisions"]["items"]), 2)
                restored = kit.call_tool("smartcar_manage_annotation", {
                    "action": "restore", "build_id": build_id, "var_key": key,
                    "revision": 1, "expected_revision": 2,
                })
                self.assertEqual(restored["annotation"]["display_name"], "车速")
                deleted = kit.call_tool("smartcar_manage_annotation", {
                    "action": "delete", "build_id": build_id, "var_key": key,
                    "expected_revision": restored["annotation"]["revision"],
                })
                self.assertTrue(deleted["deleted"]["deleted"])

                history = app.state.bench.history
                sid = "1" * 32
                try:
                    history.start_session(sid, device_id=device_id, build_id=device["build_id"],
                                          started_at=1_700_000_000_000)
                    history.finish_session(sid, reason="test", stopped_at=1_700_000_001_000,
                                           samples=0, dropped=0, segments=0, gaps=0, events=0)
                finally:
                    history.release_thread_connection()
                csv_path = root / "sessions.csv"
                exported_csv = kit.call_tool("smartcar_export_history", {
                    "resource": "sessions", "path": str(csv_path),
                    "filters": {"device_id": device_id},
                })
                self.assertEqual(exported_csv["rows"], 1)
                self.assertIn(sid, csv_path.read_text(encoding="utf-8-sig"))

    def test_organize_variables_adds_matches_to_group_and_merges_tags(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as temp:
            app = create_app(Settings(mode="host", data_dir=Path(temp) / "host", demo=True))
            with TestClient(app) as client:
                gateway = TestClientGateway(client)
                kit = McpToolkit(gateway, client_id="extended")
                snapshot = client.get("/api/v1/workspace").json()
                device_id = snapshot["selected"]
                device = next(d for d in snapshot["devices"] if d["device_id"] == device_id)
                index = client.get(f"/api/v1/indexes/{device['active_index']}").json()
                key = next(v["key"] for v in index["variables"] if "pid" in v["name"])
                kit.call_tool("smartcar_manage_scheme", {"action": "create", "name": "auto-plan"})
                kit.call_tool("smartcar_manage_scheme", {"action": "load", "name": "auto-plan"})

                preview = kit.call_tool("smartcar_organize_variables", {
                    "device_id": device_id, "query": "pid", "groups": ["pid"],
                    "tags": ["PID", "控制"], "period_ms": 30, "dry_run": True,
                })
                self.assertTrue(preview["dry_run"])
                self.assertEqual(preview["matched"], 1)
                self.assertEqual(preview["variables"][0]["key"], key)
                groups = kit.call_tool("smartcar_list_groups", {"device_id": device_id})
                self.assertNotIn("pid", [group["name"] for group in groups["groups"]])

                applied = kit.call_tool("smartcar_organize_variables", {
                    "device_id": device_id, "query": "pid", "groups": ["pid"],
                    "tags": ["PID", "控制"], "period_ms": 30,
                })
                self.assertEqual(applied["groups"][0]["created"], True)
                self.assertEqual(applied["groups"][0]["added"], 1)
                self.assertEqual(applied["tags"][0]["status"], "updated")
                groups = kit.call_tool("smartcar_list_groups", {"device_id": device_id})
                group = next(group for group in groups["groups"] if group["name"] == "pid")
                self.assertEqual(group["variables"][key], 30)
                annotation = kit.call_tool("smartcar_manage_annotation", {
                    "action": "get", "build_id": index["build_id"], "var_key": key,
                })["annotation"]
                self.assertEqual(annotation["tags"], ["PID", "控制"])

                merged = kit.call_tool("smartcar_organize_variables", {
                    "device_id": device_id, "query": "pid", "groups": ["pid"],
                    "tags": ["控制", "新标签"],
                })
                self.assertEqual(merged["groups"][0]["added"], 0)
                self.assertEqual(merged["groups"][0]["existing"], 1)
                annotation = kit.call_tool("smartcar_manage_annotation", {
                    "action": "get", "build_id": index["build_id"], "var_key": key,
                })["annotation"]
                self.assertEqual(annotation["tags"], ["PID", "控制", "新标签"])

    def test_device_firmware_recording_archive_routes_and_parameters(self):
        gateway = RecordingGateway()
        kit = McpToolkit(gateway, client_id="routing")
        ports = kit.call_tool("smartcar_control_device", {"action": "ports"})
        self.assertEqual(ports["ports"][0]["port"], "COM9")
        kit.call_tool("smartcar_control_device", {
            "action": "connect", "stable_id": "usb-9", "port": "COM9", "baud": 921600,
        })
        kit.call_tool("smartcar_control_device", {"action": "select", "device_id": "dev-1"})
        kit.call_tool("smartcar_control_device", {"action": "reconnect", "device_id": "dev-1"})
        kit.call_tool("smartcar_control_device", {"action": "disconnect", "device_id": "dev-1"})
        kit.call_tool("smartcar_control_device", {
            "action": "join_edge", "endpoint": "https://192.0.2.10:8765", "alias": "一号车",
        })
        kit.call_tool("smartcar_control_device", {"action": "recover", "device_id": "dev-1"})

        kit.call_tool("smartcar_manage_firmware", {"action": "list"})
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as temp:
            blob = Path(temp) / "firmware.axf"
            blob.write_bytes(b"ELF-TEST")
            imported = kit.call_tool("smartcar_manage_firmware", {
                "action": "import_elf", "path": str(blob),
            })
            self.assertEqual(imported["index"]["digest"], "idx")
        kit.call_tool("smartcar_manage_firmware", {
            "action": "bind", "index_digest": "idx", "device_id": "dev-1",
        })

        gateway.snapshot["devices"][0].update(source="remote", transport="remote", edge_revision=4)
        synced = kit.call_tool("smartcar_manage_firmware", {
            "action": "sync_edge", "index_digest": "idx", "device_id": "dev-1",
        })
        self.assertEqual(synced["index_digest"], "idx")

        started = kit.call_tool("smartcar_control_recording", {"action": "start", "device_id": "dev-1"})
        self.assertTrue(started["recording"]["active"])
        active = kit.call_tool("smartcar_control_recording", {"action": "status", "device_id": "dev-1"})
        self.assertTrue(active["recording"]["active"])
        stopped = kit.call_tool("smartcar_control_recording", {
            "action": "stop", "device_id": "dev-1", "recording_session_id": "rec-1",
        })
        self.assertFalse(stopped["recording"]["active"])
        removed = kit.call_tool("smartcar_control_recording", {
            "action": "remove_segment", "device_id": "dev-1",
            "name": "rec-1-0000.mcap", "size_bytes": 128,
        })
        self.assertTrue(removed["result"]["deleted"])

        archived = kit.call_tool("smartcar_archive_history", {
            "destination": str(Path(tempfile.gettempdir()) / "smartcar-archive-test"),
            "device_id": "dev-1",
        })
        self.assertTrue(archived["ok"])

        routes = [(call[0], call[1]) for call in gateway.calls]
        self.assertIn(("POST", "connect"), routes)
        self.assertIn(("POST", "edges"), routes)
        self.assertIn(("POST", "managed/recover"), routes)
        self.assertIn(("POST", "indexes/elf"), routes)
        self.assertIn(("POST", "indexes/edge/import"), routes)
        self.assertIn(("POST", "history/remove-segment"), routes)
        self.assertIn(("POST", "history/archive"), routes)
        elf_call = next(call for call in gateway.calls if call[1] == "indexes/elf")
        self.assertEqual(elf_call[3], b"ELF-TEST")

    def test_host_archive_endpoint_builds_direct_archive_client(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as temp:
            root = Path(temp)
            app = create_app(Settings(mode="host", data_dir=root / "host", demo=True))
            report = {"ok": True, "device_id": "demo-a", "sessions": []}
            fake = mock.Mock()
            fake.sync.return_value.to_dict.return_value = report
            with TestClient(app) as client:
                snapshot = client.get("/api/v1/workspace").json()
                device_id = snapshot["selected"]
                with mock.patch("smartcar_debug.app.HistorySync", return_value=fake) as factory:
                    response = client.post("/api/v1/history/archive", json={
                        "device_id": device_id, "destination": str(root / "archive"),
                        "include_samples": True,
                    })
                self.assertEqual(response.status_code, 200, response.text)
                self.assertTrue(response.json()["ok"])
                self.assertEqual(fake.sync.call_args.kwargs["session_ids"], None)
                args, kwargs = factory.call_args
                self.assertEqual(args[0], "http://127.0.0.1:8765")
                self.assertEqual(kwargs["device_id"], device_id)
                self.assertTrue(kwargs["include_samples"])

    def test_retention_update_persists_across_gateway_restart(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as temp:
            data_dir = Path(temp) / "host"
            settings = Settings(mode="host", data_dir=data_dir, demo=True)
            with TestClient(create_app(settings)) as client:
                response = client.post("/api/v1/retention", json={
                    "keep_recent_sessions": 7, "archive_required": True,
                })
                self.assertEqual(response.status_code, 200, response.text)
            with TestClient(create_app(settings)) as client:
                restored = client.get("/api/v1/retention").json()
                self.assertEqual(restored["keep"], 7)
                self.assertTrue(restored["archive_required"])


class _ProxyHTTP:
    def __init__(self):
        self.is_closed = False
        self.calls = []

    async def request(self, method, route, **kwargs):
        self.calls.append((method, route, kwargs))
        return httpx.Response(200, json={"items": [{"forwarded": True}]})

    async def aclose(self):
        self.is_closed = True


class _ProxyRemote(RemoteTransport):
    def __init__(self):
        super().__init__("https://192.0.2.10", "一号车", "edge-proxy", "", "")
        self.http = _ProxyHTTP()
        self.remote = {"device_id": "mcu-remote", "param_flash": True}
        self.snapshot = {"revision": 4, "devices": [], "device_schemes": {}, "schemes": {}}
        self.online = True
        self.session = "session-remote"
        self.task = None


class RemoteAnnotationProxyTests(unittest.TestCase):
    def test_host_proxies_annotation_routes_to_selected_remote_edge(self):
        with tempfile.TemporaryDirectory() as temp:
            app = create_app(Settings(mode="host", data_dir=Path(temp) / "host", demo=True))
            with TestClient(app) as client:
                bench = app.state.bench
                remote = _ProxyRemote()
                bench.add_device("edge-proxy", "edge-proxy", remote)
                bench.config["selected"] = "edge-proxy"
                foreign = {"Origin": "https://other.test"}
                for route in ("/api/v1/annotations", "/api/v1/retention", "/api/v1/retention/run"):
                    self.assertEqual(client.post(route, headers=foreign, json={}).status_code, 403)
                oversized = client.put("/api/v1/annotations/build/key", content=b" " * (1024 * 1024 + 1))
                self.assertEqual(oversized.status_code, 413)
                self.assertFalse(remote.http.calls)
                response = client.get("/api/v1/annotations", params={"limit": 5})
                self.assertEqual(response.status_code, 200, response.text)
                self.assertTrue(response.json()["items"][0]["forwarded"])
                self.assertEqual(remote.http.calls[0][0:2], ("GET", "annotations"))
                posted = client.put("/api/v1/annotations/build/key", json={"display_name": "X"})
                self.assertEqual(posted.status_code, 200, posted.text)
                self.assertEqual(remote.http.calls[-1][0:2], ("PUT", "annotations/build/key"))
                self.assertIn(b"display_name", remote.http.calls[-1][2]["content"])
                retention = client.get("/api/v1/retention")
                self.assertEqual(retention.status_code, 200, retention.text)
                self.assertEqual(remote.http.calls[-1][0:2], ("GET", "retention"))
                updated = client.post("/api/v1/retention", json={"keep_recent_sessions": 4})
                self.assertEqual(updated.status_code, 200, updated.text)
                self.assertEqual(remote.http.calls[-1][0:2], ("POST", "retention"))


if __name__ == "__main__":
    unittest.main()
