"""Tests for ``tools/mcp_grant.py`` (MCP write grant helper CLI).

No real board, Edge, Host service, serial port or MCP write tool is touched.
Gateway reads are served either by an injected fake ``GatewayClient`` or by a
loopback ``http.server`` replica on 127.0.0.1.  All grant/audit files live in
temporary directories.  A compatibility check validates generated grants with
the legacy CLI file validator, but never invokes
``smartcar_write_parameters``.
"""

from __future__ import annotations

import contextlib
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import re
import shutil
import stat
import sys
import tempfile
import threading
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
for _path in (ROOT / "gateway", ROOT / "tools"):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import mcp_grant as grant_cli  # noqa: E402
from mcp_grant import validate_grant_entry as _validate_grant  # noqa: E402

NOW_MS = 1_800_000_000_000  # 2027-01-15T08:00:00.000Z
SECRET_TOKEN = "e18-mcp-grant-secret-token-9c4f"
HOST_DEVICE = "edge-car01"
EDGE_DEVICE = "serial-6083a6686d674342"
SESSION_ID = "a41ed1afc596423a8c052e1c94cb289a"
INDEX_DIGEST = "8fc87f7e0e0da995e6fb8cf7f5b2d9dd869aae18bac240b46b92b45b9c6e912c"
BUILD_ID = "3bbad6aed3bb8d9cfe88c4d1e9270d5f"
KEY_KP = "d390d0c1bd04c278aa47727ca8282b57"
KEY_TEST = "ebf13e1c6fda9cf8536dd8b8e51ab44f"
KEY_RO = "11111111111111111111111111111111"
KEY_DUP_A = "22222222222222222222222222222222"
KEY_DUP_B = "33333333333333333333333333333333"

GRANT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,99}$")


def make_index(*, digest: str = INDEX_DIGEST, build_id: str = BUILD_ID,
               variables: list[dict] | None = None) -> dict:
    if variables is None:
        variables = [
            {"key": KEY_KP, "name": "speed_pid.kp", "file": "demo.c", "line": 5,
             "writable": True, "readable": True, "encoding": "float", "size": 4,
             "type_name": "float", "unit": "demo.c", "scope": "global",
             "address": 268435472, "section": ".data"},
            {"key": KEY_TEST, "name": "test", "file": "demo.c", "line": 9,
             "writable": True, "readable": True, "encoding": "unsigned", "size": 4,
             "type_name": "unsigned int", "unit": "demo.c", "scope": "global",
             "address": 268435476, "section": ".data"},
            {"key": KEY_RO, "name": "const_ro", "file": "demo.c", "line": 11,
             "writable": False, "readable": True, "encoding": "unsigned", "size": 4,
             "type_name": "unsigned int", "unit": "demo.c", "scope": "global",
             "address": 268435480, "section": ".rodata"},
            {"key": KEY_DUP_A, "name": "dup_name", "file": "a.c", "line": 1,
             "writable": True, "readable": True, "encoding": "unsigned", "size": 4,
             "type_name": "unsigned int", "unit": "a.c", "scope": "global",
             "address": 268435484, "section": ".data"},
            {"key": KEY_DUP_B, "name": "dup_name", "file": "b.c", "line": 2,
             "writable": True, "readable": True, "encoding": "unsigned", "size": 4,
             "type_name": "unsigned int", "unit": "b.c", "scope": "global",
             "address": 268435488, "section": ".data"},
        ]
    return {"digest": digest, "build_id": build_id, "format": 1,
            "artifact": "a" * 64, "parser": 1, "endian": "little",
            "variables": variables}


def make_device(device_id: str = HOST_DEVICE, **overrides) -> dict:
    device = {
        "device_id": device_id,
        "name": "car-01",
        "session_id": SESSION_ID,
        "build_id": BUILD_ID,
        "active_index": INDEX_DIGEST,
        "online": True,
        "selected": True,
        "transport": "remote" if device_id.startswith("edge-") else "usb_cdc",
        "link_state": "online",
        "sample_state": "idle",
    }
    device.update(overrides)
    return device


def make_workspace(devices: list[dict], selected: str | None = None,
                   revision: int = 5) -> dict:
    if selected is None:
        selected = devices[0]["device_id"] if devices else None
    return {
        "type": "snapshot",
        "workspace_id": "default",
        "revision": revision,
        "selected": selected,
        "devices": devices,
        "watch": {},
        "plots": {},
        "schemes": {},
    }


class StubClient(grant_cli.GatewayClient):
    """Injected read-only fake for /devices, /workspace and /indexes/{digest}."""

    def __init__(self, *, devices: list[dict] | None = None,
                 workspace: dict | None = None,
                 indexes: dict[str, dict] | None = None,
                 errors: dict[tuple[str, str], Exception] | None = None):
        self.devices = [make_device(HOST_DEVICE)] if devices is None else devices
        self.workspace = make_workspace(self.devices) if workspace is None else workspace
        self.indexes = {INDEX_DIGEST: make_index()} if indexes is None else indexes
        self.errors = dict(errors or {})
        self.calls: list[tuple[str, str]] = []

    def request(self, method: str, route: str, *, params=None, body=None):
        self.calls.append((method, route))
        key = (method.upper(), route)
        if key in self.errors:
            raise self.errors[key]
        if key == ("GET", "/api/v1/devices"):
            return json.loads(json.dumps(self.devices, ensure_ascii=False))
        if key == ("GET", "/api/v1/workspace"):
            return json.loads(json.dumps(self.workspace, ensure_ascii=False))
        prefix = "/api/v1/indexes/"
        if key[0] == "GET" and route.startswith(prefix):
            digest = route[len(prefix):]
            if digest in self.indexes:
                return json.loads(json.dumps(self.indexes[digest], ensure_ascii=False))
        raise grant_cli.GatewayHttpError(404, method, route, detail="Not Found")


class GrantCliTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="mcp-grant-test-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.out = self.tmp / "grant.json"

    def run_cli(self, argv: list[str], *, client=None, env=None, now_ms=NOW_MS):
        stdout = io.StringIO()
        stderr = io.StringIO()
        code = grant_cli.main(argv, stdout=stdout, stderr=stderr, env=env or {},
                              client=client, now_ms=now_ms)
        out_text = stdout.getvalue()
        err_text = stderr.getvalue()
        out_json = json.loads(out_text) if out_text.strip() else None
        err_json = json.loads(err_text) if err_text.strip() else None
        return code, out_json, out_text, err_json, err_text

    def create_argv(self, *extra: str, device_id: str = HOST_DEVICE) -> list[str]:
        return [
            "create",
            "--device-id", device_id,
            "--operator", "alice",
            "--variable-name", "speed_pid.kp",
            "--max-writes", "2",
            "--ttl-seconds", "300",
            "--out", str(self.out),
            *extra,
        ]

    def assert_no_temp_files(self):
        leftovers = list(self.tmp.glob(".mcp-grant-*.tmp"))
        self.assertEqual(leftovers, [])


class CreateTests(GrantCliTestBase):
    def test_create_by_variable_name_generates_complete_strict_grant(self):
        client = StubClient()
        code, summary, _, err_json, err_text = self.run_cli(
            self.create_argv("--grant-id", "tune-001", "--note", "kp only"),
            client=client)
        self.assertEqual(code, 0, err_text)
        self.assertIsNone(err_json)
        self.assertTrue(summary["ok"])
        self.assertEqual(summary["command"], "create")
        self.assertFalse(summary["dry_run"])
        self.assertTrue(summary["written"])
        self.assertEqual(summary["out"], str(self.out))
        self.assertEqual(summary["resolved_variables"][0]["name"], "speed_pid.kp")
        self.assertEqual(summary["resolved_variables"][0]["key"], KEY_KP)
        self.assertIn("0600", summary["permission"]["note"])
        self.assertEqual(summary["permission"]["mode"], "0600")
        self.assertTrue(self.out.is_file())
        self.assert_no_temp_files()

        grant = json.loads(self.out.read_text(encoding="utf-8"))
        self.assertEqual(set(grant), {
            "version", "grant_id", "operator", "device_id", "session_id",
            "index_digest", "build_id", "variables", "expires_at", "max_writes",
            "allow_flash", "revoked", "note", "created_at",
        })
        self.assertEqual(grant["version"], 1)
        self.assertEqual(grant["grant_id"], "tune-001")
        self.assertEqual(grant["operator"], "alice")
        self.assertEqual(grant["device_id"], HOST_DEVICE)
        self.assertEqual(grant["session_id"], SESSION_ID)
        self.assertEqual(grant["index_digest"], INDEX_DIGEST)
        self.assertEqual(grant["build_id"], BUILD_ID)
        self.assertEqual(grant["variables"], [KEY_KP])
        self.assertEqual(grant["expires_at"], NOW_MS + 300_000)
        self.assertIsInstance(grant["expires_at"], int)
        self.assertEqual(grant["max_writes"], 2)
        self.assertIs(grant["allow_flash"], False)
        self.assertIs(grant["revoked"], False)
        self.assertEqual(grant["note"], "kp only")
        self.assertEqual(grant["created_at"], grant_cli._iso(NOW_MS))

        # Only read-only GETs; never any workspace write/POST.
        self.assertEqual([call[0] for call in client.calls], ["GET", "GET", "GET"])
        self.assertEqual(client.calls, [
            ("GET", "/api/v1/devices"),
            ("GET", "/api/v1/workspace"),
            ("GET", f"/api/v1/indexes/{INDEX_DIGEST}"),
        ])
        self.assertFalse(any(method != "GET" for method, _ in client.calls))
        # Gateway's own strict validator accepts the generated grant.
        normalized = _validate_grant(grant)
        self.assertEqual(normalized["expires_at_ms"], NOW_MS + 300_000)
        self.assertEqual(normalized["variables"], [KEY_KP])
        self.assertIs(normalized["allow_flash"], False)

    def test_create_by_var_key_and_mixed_dedupe(self):
        client = StubClient()
        code, summary, _, _, err_text = self.run_cli([
            "create", "--device-id", HOST_DEVICE, "--operator", "bob",
            "--var-key", KEY_TEST, "--variable-name", "speed_pid.kp",
            "--var-key", KEY_KP, "--max-writes", "1",
            "--expires-at", str(NOW_MS + 60_000), "--out", str(self.out),
        ], client=client)
        self.assertEqual(code, 0, err_text)
        grant = json.loads(self.out.read_text(encoding="utf-8"))
        self.assertEqual(grant["variables"], [KEY_TEST, KEY_KP])
        self.assertEqual(grant["expires_at"], NOW_MS + 60_000)
        self.assertEqual(grant["max_writes"], 1)
        self.assertEqual(grant["operator"], "bob")
        self.assertEqual(len(summary["resolved_variables"]), 2)
        self.assertEqual(summary["resolved_variables"][0]["source"], "key")

    def test_create_comma_separated_variables(self):
        client = StubClient()
        code, _, _, _, err_text = self.run_cli([
            "create", "--device-id", HOST_DEVICE, "--operator", "alice",
            "--variable-name", "speed_pid.kp, test",
            "--out", str(self.out),
        ], client=client)
        self.assertEqual(code, 0, err_text)
        grant = json.loads(self.out.read_text(encoding="utf-8"))
        self.assertEqual(grant["variables"], [KEY_KP, KEY_TEST])
        self.assertEqual(grant["max_writes"], 1)  # safe default

    def test_create_edge_direct_device_key(self):
        edge_device = make_device(EDGE_DEVICE)
        client = StubClient(devices=[edge_device])
        code, summary, _, _, err_text = self.run_cli(
            self.create_argv(device_id=EDGE_DEVICE), client=client)
        self.assertEqual(code, 0, err_text)
        self.assertEqual(summary["grant"]["device_id"], EDGE_DEVICE)
        self.assertEqual(summary["grant"]["session_id"], SESSION_ID)

    def test_create_host_remote_device_key(self):
        host_device = make_device("edge-abc123", transport="remote")
        client = StubClient(devices=[host_device])
        code, summary, _, _, err_text = self.run_cli(
            self.create_argv(device_id="edge-abc123"), client=client)
        self.assertEqual(code, 0, err_text)
        self.assertEqual(summary["grant"]["device_id"], "edge-abc123")

    def test_wrong_device_key_reports_not_found_with_exit_3(self):
        client = StubClient(devices=[make_device(EDGE_DEVICE)])
        code, _, _, err, err_text = self.run_cli(
            self.create_argv(device_id=HOST_DEVICE), client=client)
        self.assertEqual(code, grant_cli.EXIT_NOT_FOUND)
        self.assertEqual(err["error"]["code"], "DEVICE_NOT_FOUND")
        self.assertEqual(err["error"]["details"]["device_id"], HOST_DEVICE)
        self.assertIn(EDGE_DEVICE, err["error"]["details"]["known_device_ids"])
        self.assertIn("serial-", err_text)
        self.assertFalse(self.out.exists())

    def test_create_warnings_for_unselected_offline_device(self):
        device = make_device(online=False)
        other = make_device("edge-other", selected=True)
        workspace = make_workspace([device, other], selected="edge-other")
        client = StubClient(devices=[device, other], workspace=workspace)
        code, summary, _, _, err_text = self.run_cli(
            self.create_argv("--dry-run"), client=client)
        self.assertEqual(code, 0, err_text)
        codes = {item["code"] for item in summary["warnings"]}
        self.assertIn("DEVICE_OFFLINE", codes)
        self.assertIn("DEVICE_NOT_SELECTED", codes)
        self.assertFalse(self.out.exists())

    def test_create_default_grant_id_is_random_and_valid(self):
        ids = set()
        for _ in range(2):
            out = self.tmp / f"grant-{len(ids)}.json"
            client = StubClient()
            code, summary, _, _, err_text = self.run_cli([
                "create", "--device-id", HOST_DEVICE, "--operator", "alice",
                "--variable-name", "speed_pid.kp", "--out", str(out),
            ], client=client)
            self.assertEqual(code, 0, err_text)
            grant_id = summary["grant"]["grant_id"]
            self.assertRegex(grant_id, GRANT_ID_RE)
            self.assertTrue(grant_id.startswith("grant-"))
            ids.add(grant_id)
        self.assertEqual(len(ids), 2)

    def test_create_rejects_invalid_grant_id(self):
        for bad in ("-bad", "has space", "bad/char", "x" * 101):
            code, _, _, err, _ = self.run_cli(
                self.create_argv(f"--grant-id={bad}"), client=StubClient())
            self.assertEqual(code, grant_cli.EXIT_USAGE)
            self.assertEqual(err["error"]["code"], "INVALID_GRANT_ID")
        self.assertFalse(self.out.exists())

    def test_create_dry_run_does_not_write_and_redacts_token(self):
        client = StubClient()
        code, summary, out_text, _, err_text = self.run_cli(
            self.create_argv("--dry-run"),
            client=client, env={"SMARTCAR_MCP_TOKEN": SECRET_TOKEN})
        self.assertEqual(code, 0, err_text)
        self.assertTrue(summary["dry_run"])
        self.assertFalse(summary["written"])
        self.assertIsNone(summary["out"])
        self.assertFalse(self.out.exists())
        self.assertEqual(summary["grant"]["variables"], [KEY_KP])
        self.assertIn("dry-run", summary["note"])
        self.assertNotIn(SECRET_TOKEN, out_text)
        self.assertNotIn(SECRET_TOKEN, err_text)
        self.assertNotIn("Authorization", out_text)

    def test_create_requires_out_unless_dry_run(self):
        code, _, _, err, _ = self.run_cli([
            "create", "--device-id", HOST_DEVICE, "--operator", "alice",
            "--variable-name", "speed_pid.kp",
        ], client=StubClient())
        self.assertEqual(code, grant_cli.EXIT_USAGE)
        self.assertEqual(err["error"]["code"], "OUT_REQUIRED")

    def test_create_auto_detects_devices_workspace_mismatch_warning(self):
        device = make_device()
        listed = make_device(build_id="f" * 32)
        client = StubClient(devices=[listed], workspace=make_workspace([device]))
        code, summary, _, _, err_text = self.run_cli(
            self.create_argv("--dry-run"), client=client)
        self.assertEqual(code, 0, err_text)
        codes = {item["code"] for item in summary["warnings"]}
        self.assertIn("DEVICES_WORKSPACE_MISMATCH", codes)


class ExpiryAndLimitsTests(GrantCliTestBase):
    def test_default_ttl_is_600_seconds(self):
        code, summary, _, _, err_text = self.run_cli([
            "create", "--device-id", HOST_DEVICE, "--operator", "alice",
            "--variable-name", "speed_pid.kp", "--out", str(self.out),
        ], client=StubClient())
        self.assertEqual(code, 0, err_text)
        self.assertEqual(summary["grant"]["expires_at"], NOW_MS + 600_000)

    def test_ttl_seconds_validation_and_value(self):
        code, summary, _, _, err_text = self.run_cli(
            self.create_argv("--ttl-seconds", "120"), client=StubClient())
        self.assertEqual(code, 0, err_text)
        self.assertEqual(summary["grant"]["expires_at"], NOW_MS + 120_000)
        for bad in ("0", "-5", "abc", "1.5"):
            self.out.unlink(missing_ok=True)
            code, _, _, err, _ = self.run_cli(
                ["create", "--device-id", HOST_DEVICE, "--operator", "alice",
                 "--variable-name", "speed_pid.kp", "--ttl-seconds", bad,
                 "--out", str(self.out)], client=StubClient())
            self.assertEqual(code, grant_cli.EXIT_USAGE, bad)
            self.assertEqual(err["error"]["code"], "INVALID_TTL_SECONDS")
            self.assertFalse(self.out.exists())

    def test_expires_at_epoch_ms_and_iso(self):
        expires = NOW_MS + 90_000
        code, summary, _, _, err_text = self.run_cli([
            "create", "--device-id", HOST_DEVICE, "--operator", "alice",
            "--variable-name", "speed_pid.kp", "--expires-at", str(expires),
            "--out", str(self.out),
        ], client=StubClient())
        self.assertEqual(code, 0, err_text)
        self.assertEqual(summary["grant"]["expires_at"], expires)

        iso_text = "2030-01-01T00:00:00+08:00"
        expected = int(datetime.fromisoformat(iso_text).timestamp() * 1000)
        out2 = self.tmp / "iso.json"
        code, summary, _, _, err_text = self.run_cli([
            "create", "--device-id", HOST_DEVICE, "--operator", "alice",
            "--variable-name", "speed_pid.kp", "--expires-at", iso_text,
            "--out", str(out2),
        ], client=StubClient())
        self.assertEqual(code, 0, err_text)
        self.assertEqual(summary["grant"]["expires_at"], expected)
        self.assertIsInstance(summary["grant"]["expires_at"], int)

        code, summary, _, _, err_text = self.run_cli([
            "create", "--device-id", HOST_DEVICE, "--operator", "alice",
            "--variable-name", "speed_pid.kp",
            "--expires-at", "2030-01-01T00:00:00Z",
            "--out", str(self.tmp / "z.json"),
        ], client=StubClient())
        self.assertEqual(code, 0, err_text)

    def test_expires_at_rejects_past_naive_and_bad_values(self):
        for bad in (str(NOW_MS - 1), str(NOW_MS), "2030-01-01T00:00:00",
                    "not-a-date", "0", "-10"):
            self.out.unlink(missing_ok=True)
            code, _, _, err, _ = self.run_cli([
                "create", "--device-id", HOST_DEVICE, "--operator", "alice",
                "--variable-name", "speed_pid.kp", "--expires-at", bad,
                "--out", str(self.out),
            ], client=StubClient())
            self.assertEqual(code, grant_cli.EXIT_USAGE, bad)
            self.assertEqual(err["error"]["code"], "EXPIRES_AT_INVALID")
            self.assertFalse(self.out.exists())

    def test_ttl_and_expires_at_mutually_exclusive(self):
        code, _, _, err, _ = self.run_cli([
            "create", "--device-id", HOST_DEVICE, "--operator", "alice",
            "--variable-name", "speed_pid.kp", "--ttl-seconds", "60",
            "--expires-at", str(NOW_MS + 60_000), "--out", str(self.out),
        ], client=StubClient())
        self.assertEqual(code, grant_cli.EXIT_USAGE)
        self.assertIsNotNone(err)

    def test_max_writes_validation_boundaries(self):
        for good in ("1", "1000"):
            out = self.tmp / f"mw-{good}.json"
            code, summary, _, _, err_text = self.run_cli([
                "create", "--device-id", HOST_DEVICE, "--operator", "alice",
                "--variable-name", "speed_pid.kp", "--max-writes", good,
                "--out", str(out),
            ], client=StubClient())
            self.assertEqual(code, 0, err_text)
            self.assertEqual(summary["grant"]["max_writes"], int(good))
        for bad in ("0", "-1", "1001", "abc", "1.5", "true"):
            out = self.tmp / f"bad-{bad}.json"
            code, _, _, err, _ = self.run_cli([
                "create", "--device-id", HOST_DEVICE, "--operator", "alice",
                "--variable-name", "speed_pid.kp", "--max-writes", bad,
                "--out", str(out),
            ], client=StubClient())
            self.assertEqual(code, grant_cli.EXIT_USAGE, bad)
            self.assertEqual(err["error"]["code"], "INVALID_MAX_WRITES")
            self.assertFalse(out.exists())

    def test_allow_flash_is_rejected_and_no_file_written(self):
        client = StubClient()
        code, out_json, out_text, err, err_text = self.run_cli(
            self.create_argv("--allow-flash"), client=client)
        self.assertEqual(code, grant_cli.EXIT_USAGE)
        self.assertIsNone(out_json)
        self.assertEqual(out_text, "")
        self.assertEqual(err["error"]["code"], "FLASH_FORBIDDEN")
        self.assertIn("PERSIST", err["error"]["message"])
        self.assertIn("Flash", err["error"]["message"])
        self.assertFalse(self.out.exists())
        self.assertEqual(client.calls, [])  # rejected before any gateway call
        self.assertNotIn("Traceback", err_text)

    def test_operator_validation_and_default(self):
        code, summary, _, _, err_text = self.run_cli([
            "create", "--device-id", HOST_DEVICE,
            "--variable-name", "speed_pid.kp", "--dry-run",
        ], client=StubClient(), env={"USERNAME": "env-user"})
        self.assertEqual(code, 0, err_text)
        self.assertEqual(summary["grant"]["operator"], "env-user")
        code, _, _, err, _ = self.run_cli([
            "create", "--device-id", HOST_DEVICE, "--operator", "   ",
            "--variable-name", "speed_pid.kp", "--dry-run",
        ], client=StubClient())
        self.assertEqual(code, grant_cli.EXIT_USAGE)
        self.assertEqual(err["error"]["code"], "INVALID_OPERATOR")
        code, _, _, err, _ = self.run_cli([
            "create", "--device-id", HOST_DEVICE, "--operator", "x" * 101,
            "--variable-name", "speed_pid.kp", "--dry-run",
        ], client=StubClient())
        self.assertEqual(code, grant_cli.EXIT_USAGE)
        self.assertEqual(err["error"]["code"], "INVALID_OPERATOR")


class VariableResolutionTests(GrantCliTestBase):
    def test_variable_name_not_found_exit_3(self):
        client = StubClient()
        code, _, _, err, _ = self.run_cli([
            "create", "--device-id", HOST_DEVICE, "--operator", "alice",
            "--variable-name", "no_such_var", "--out", str(self.out),
        ], client=client)
        self.assertEqual(code, grant_cli.EXIT_NOT_FOUND)
        self.assertEqual(err["error"]["code"], "VARIABLE_NOT_FOUND")
        self.assertEqual(err["error"]["details"]["variable_name"], "no_such_var")
        self.assertFalse(self.out.exists())

    def test_var_key_not_found_exit_3(self):
        code, _, _, err, _ = self.run_cli([
            "create", "--device-id", HOST_DEVICE, "--operator", "alice",
            "--var-key", "f" * 32, "--out", str(self.out),
        ], client=StubClient())
        self.assertEqual(code, grant_cli.EXIT_NOT_FOUND)
        self.assertEqual(err["error"]["code"], "VARIABLE_NOT_FOUND")
        self.assertEqual(err["error"]["details"]["var_key"], "f" * 32)
        self.assertFalse(self.out.exists())

    def test_ambiguous_variable_name_exit_4(self):
        code, _, _, err, _ = self.run_cli([
            "create", "--device-id", HOST_DEVICE, "--operator", "alice",
            "--variable-name", "dup_name", "--out", str(self.out),
        ], client=StubClient())
        self.assertEqual(code, grant_cli.EXIT_CONFLICT)
        self.assertEqual(err["error"]["code"], "AMBIGUOUS_VARIABLE")
        matches = err["error"]["details"]["matches"]
        self.assertEqual({item["key"] for item in matches}, {KEY_DUP_A, KEY_DUP_B})
        self.assertFalse(self.out.exists())

    def test_non_writable_variable_rejected_exit_4(self):
        code, _, _, err, _ = self.run_cli([
            "create", "--device-id", HOST_DEVICE, "--operator", "alice",
            "--variable-name", "const_ro", "--out", str(self.out),
        ], client=StubClient())
        self.assertEqual(code, grant_cli.EXIT_CONFLICT)
        self.assertEqual(err["error"]["code"], "VARIABLE_NOT_WRITABLE")
        self.assertFalse(self.out.exists())

    def test_missing_variable_argument_exit_2(self):
        client = StubClient()
        code, _, _, err, _ = self.run_cli([
            "create", "--device-id", HOST_DEVICE, "--operator", "alice",
            "--out", str(self.out),
        ], client=client)
        self.assertEqual(code, grant_cli.EXIT_USAGE)
        self.assertEqual(err["error"]["code"], "MISSING_VARIABLE")
        self.assertEqual(client.calls, [])

    def test_more_than_32_variables_rejected_exit_2(self):
        variables = [
            {"key": f"{i:032x}", "name": f"v{i}", "file": "many.c",
             "writable": True, "readable": True, "encoding": "unsigned",
             "size": 4, "type_name": "unsigned int", "address": 0x20000000 + i * 4}
            for i in range(1, 34)
        ]
        client = StubClient(indexes={INDEX_DIGEST: make_index(variables=variables)})
        argv = ["create", "--device-id", HOST_DEVICE, "--operator", "alice",
                "--out", str(self.out)]
        for i in range(1, 34):
            argv.extend(["--variable-name", f"v{i}"])
        code, _, _, err, _ = self.run_cli(argv, client=client)
        self.assertEqual(code, grant_cli.EXIT_USAGE)
        self.assertEqual(err["error"]["code"], "TOO_MANY_VARIABLES")
        self.assertFalse(self.out.exists())

    def test_name_lookup_is_exact_match(self):
        code, _, _, err, _ = self.run_cli([
            "create", "--device-id", HOST_DEVICE, "--operator", "alice",
            "--variable-name", "SPEED_PID.KP", "--out", str(self.out),
        ], client=StubClient())
        self.assertEqual(code, grant_cli.EXIT_NOT_FOUND)
        self.assertEqual(err["error"]["code"], "VARIABLE_NOT_FOUND")


class GatewayErrorPathTests(GrantCliTestBase):
    def test_device_without_active_index_exit_3(self):
        device = make_device(active_index=None)
        client = StubClient(devices=[device])
        code, _, _, err, _ = self.run_cli(self.create_argv(), client=client)
        self.assertEqual(code, grant_cli.EXIT_NOT_FOUND)
        self.assertEqual(err["error"]["code"], "INDEX_NOT_FOUND")
        self.assertFalse(self.out.exists())

    def test_index_404_exit_3(self):
        client = StubClient(indexes={})
        code, _, _, err, _ = self.run_cli(self.create_argv(), client=client)
        self.assertEqual(code, grant_cli.EXIT_NOT_FOUND)
        self.assertEqual(err["error"]["code"], "INDEX_NOT_FOUND")
        self.assertFalse(self.out.exists())

    def test_index_build_mismatch_exit_4(self):
        client = StubClient(indexes={INDEX_DIGEST: make_index(build_id="f" * 32)})
        code, _, _, err, _ = self.run_cli(self.create_argv(), client=client)
        self.assertEqual(code, grant_cli.EXIT_CONFLICT)
        self.assertEqual(err["error"]["code"], "INDEX_MISMATCH")
        self.assertFalse(self.out.exists())

    def test_index_digest_mismatch_exit_4(self):
        index = make_index()
        index["digest"] = "e" * 64
        client = StubClient(indexes={INDEX_DIGEST: index})
        code, _, _, err, _ = self.run_cli(self.create_argv(), client=client)
        self.assertEqual(code, grant_cli.EXIT_CONFLICT)
        self.assertEqual(err["error"]["code"], "INDEX_MISMATCH")

    def test_missing_session_and_build_errors(self):
        device = make_device(session_id="")
        code, _, _, err, _ = self.run_cli(
            self.create_argv("--dry-run"), client=StubClient(devices=[device]))
        self.assertEqual(code, grant_cli.EXIT_CONFLICT)
        self.assertEqual(err["error"]["code"], "DEVICE_SESSION_MISSING")

        device = make_device(build_id="")
        index = make_index(build_id="")
        code, _, _, err, _ = self.run_cli(
            self.create_argv("--dry-run"),
            client=StubClient(devices=[device], indexes={INDEX_DIGEST: index}))
        self.assertEqual(code, grant_cli.EXIT_CONFLICT)
        self.assertEqual(err["error"]["code"], "BUILD_ID_MISSING")

        # build_id fallback from the index when the device snapshot omits it.
        device = make_device(build_id="")
        code, summary, _, _, err_text = self.run_cli(
            self.create_argv("--dry-run"), client=StubClient(devices=[device]))
        self.assertEqual(code, 0, err_text)
        self.assertEqual(summary["grant"]["build_id"], BUILD_ID)

    def test_http_401_forbidden_exit_1(self):
        client = StubClient(errors={
            ("GET", "/api/v1/devices"): grant_cli.GatewayHttpError(
                401, "GET", "/api/v1/devices", detail="unauthorized"),
        })
        code, _, _, err, _ = self.run_cli(self.create_argv(), client=client)
        self.assertEqual(code, grant_cli.EXIT_ERROR)
        self.assertEqual(err["error"]["code"], "GATEWAY_FORBIDDEN")
        self.assertEqual(err["error"]["details"]["status"], 401)

    def test_transport_error_exit_1(self):
        client = StubClient(errors={
            ("GET", "/api/v1/devices"): grant_cli.GatewayTransportError(
                f"无法连接网关：connection refused Bearer {SECRET_TOKEN}"),
        })
        code, _, _, err, err_text = self.run_cli(
            self.create_argv(), client=client,
            env={"SMARTCAR_MCP_TOKEN": SECRET_TOKEN})
        self.assertEqual(code, grant_cli.EXIT_ERROR)
        self.assertEqual(err["error"]["code"], "GATEWAY_UNAVAILABLE")
        self.assertNotIn(SECRET_TOKEN, err_text)
        self.assertIn("<redacted>", err_text)

    def test_protocol_error_exit_1(self):
        client = StubClient(devices={"not": "a list"},
                            workspace=make_workspace([]))
        code, _, _, err, _ = self.run_cli(self.create_argv(), client=client)
        self.assertEqual(code, grant_cli.EXIT_ERROR)
        self.assertEqual(err["error"]["code"], "GATEWAY_PROTOCOL_ERROR")

    def test_output_path_directory_exit_2(self):
        directory = self.tmp / "as-dir"
        directory.mkdir()
        code, _, _, err, _ = self.run_cli([
            "create", "--device-id", HOST_DEVICE, "--operator", "alice",
            "--variable-name", "speed_pid.kp", "--out", str(directory),
        ], client=StubClient())
        self.assertEqual(code, grant_cli.EXIT_USAGE)
        self.assertEqual(err["error"]["code"], "OUTPUT_IS_DIRECTORY")


class StatusAndRevokeTests(GrantCliTestBase):
    def make_grant_file(self, name: str = "grant.json", *,
                        grant_id: str = "g1", **overrides) -> Path:
        grant = {
            "version": 1,
            "grant_id": grant_id,
            "operator": "alice",
            "device_id": HOST_DEVICE,
            "session_id": SESSION_ID,
            "index_digest": INDEX_DIGEST,
            "build_id": BUILD_ID,
            "variables": [KEY_KP],
            "expires_at": NOW_MS + 300_000,
            "max_writes": 3,
            "allow_flash": False,
            "revoked": False,
            "note": "test",
            "created_at": grant_cli._iso(NOW_MS),
        }
        grant.update(overrides)
        path = self.tmp / name
        path.write_text(json.dumps(grant, ensure_ascii=False, indent=2), encoding="utf-8")
        return path

    def test_status_active_without_network(self):
        path = self.make_grant_file()
        with mock.patch.object(grant_cli, "UrllibGatewayClient",
                               side_effect=AssertionError("status must not use network")):
            code, summary, out_text, _, err_text = self.run_cli(
                ["status", "--file", str(path)])
        self.assertEqual(code, 0, err_text)
        entry = summary["grants"][0]
        self.assertTrue(entry["active"])
        self.assertEqual(entry["state"], "active")
        self.assertFalse(entry["expired"])
        self.assertFalse(entry["revoked"])
        self.assertEqual(entry["max_writes"], 3)
        self.assertEqual(entry["used_writes"], 0)
        self.assertEqual(entry["remaining_writes"], 3)
        self.assertEqual(entry["expires_at"], NOW_MS + 300_000)
        self.assertEqual(entry["expires_in_ms"], 300_000)
        self.assertFalse(summary["audit_checked"])
        self.assertIsNone(summary["audit_ok"])
        self.assertNotIn(SECRET_TOKEN, out_text)

    def test_status_expired_and_expiry_boundary(self):
        path = self.make_grant_file(expires_at=NOW_MS + 60_000)
        code, summary, _, _, _ = self.run_cli(
            ["status", "--file", str(path)], now_ms=NOW_MS + 30_000)
        self.assertEqual(code, 0)
        self.assertTrue(summary["grants"][0]["active"])
        self.assertEqual(summary["grants"][0]["expires_in_ms"], 30_000)

        code, summary, _, _, _ = self.run_cli(
            ["status", "--file", str(path)], now_ms=NOW_MS + 60_000)
        self.assertEqual(code, 0)
        entry = summary["grants"][0]
        self.assertFalse(entry["active"])
        self.assertTrue(entry["expired"])
        self.assertEqual(entry["state"], "expired")
        self.assertEqual(entry["expires_in_ms"], 0)
        self.assertEqual(entry["remaining_writes"], 3)

    def test_status_revoked_and_filter(self):
        path = self.tmp / "multi.json"
        base = json.loads(self.make_grant_file().read_text(encoding="utf-8"))
        second = {**base, "grant_id": "g2", "session_id": "b" * 32}
        path.write_text(json.dumps([{**base, "revoked": True}, second]),
                        encoding="utf-8")
        code, summary, _, _, _ = self.run_cli(["status", "--file", str(path)])
        self.assertEqual(code, 0)
        self.assertEqual(summary["count"], 2)
        self.assertEqual(summary["grants"][0]["state"], "revoked")
        self.assertTrue(summary["grants"][0]["revoked"])
        self.assertFalse(summary["grants"][0]["active"])
        self.assertTrue(summary["grants"][1]["active"])

        code, summary, _, _, _ = self.run_cli(
            ["status", "--file", str(path), "--grant-id", "g2"])
        self.assertEqual(code, 0)
        self.assertEqual(summary["count"], 1)
        self.assertEqual(summary["grants"][0]["grant_id"], "g2")

        code, _, _, err, _ = self.run_cli(
            ["status", "--file", str(path), "--grant-id", "missing"])
        self.assertEqual(code, grant_cli.EXIT_NOT_FOUND)
        self.assertEqual(err["error"]["code"], "GRANT_NOT_FOUND")

    def test_status_invalid_and_missing_file(self):
        code, _, _, err, _ = self.run_cli(
            ["status", "--file", str(self.tmp / "nope.json")])
        self.assertEqual(code, grant_cli.EXIT_USAGE)
        self.assertEqual(err["error"]["code"], "GRANT_FILE_NOT_FOUND")
        bad = self.tmp / "bad.json"
        bad.write_text("{not json", encoding="utf-8")
        code, _, _, err, _ = self.run_cli(["status", "--file", str(bad)])
        self.assertEqual(code, grant_cli.EXIT_USAGE)
        self.assertEqual(err["error"]["code"], "INVALID_GRANT_FILE")
        unknown = self.tmp / "unknown.json"
        unknown.write_text(json.dumps({"grant_id": "g", "unexpected": 1}),
                           encoding="utf-8")
        code, _, _, err, _ = self.run_cli(["status", "--file", str(unknown)])
        self.assertEqual(code, grant_cli.EXIT_USAGE)
        self.assertEqual(err["error"]["code"], "INVALID_GRANT")

    def test_status_rejects_allow_flash_grant(self):
        path = self.make_grant_file(allow_flash=True)
        code, _, _, err, _ = self.run_cli(["status", "--file", str(path)])
        self.assertEqual(code, grant_cli.EXIT_USAGE)
        self.assertEqual(err["error"]["code"], "FLASH_FORBIDDEN")

    def test_revoke_sets_flag_atomically_preserving_fields_and_shape(self):
        path = self.make_grant_file()
        before = json.loads(path.read_text(encoding="utf-8"))
        code, summary, _, _, err_text = self.run_cli(
            ["revoke", "--file", str(path), "--grant-id", "g1"])
        self.assertEqual(code, 0, err_text)
        self.assertTrue(summary["revoked"])
        self.assertTrue(summary["changed"])
        self.assertIn("0600", summary["permission"]["note"])
        after = json.loads(path.read_text(encoding="utf-8"))
        self.assertIs(after["revoked"], True)
        for key, value in before.items():
            if key == "revoked":
                continue
            self.assertEqual(after[key], value)
        self.assert_no_temp_files()
        _validate_grant(after)

        code, summary, _, _, _ = self.run_cli(
            ["revoke", "--file", str(path), "--grant-id", "g1"])
        self.assertEqual(code, 0)
        self.assertFalse(summary["changed"])
        code, status_summary, _, _, _ = self.run_cli(["status", "--file", str(path)])
        self.assertEqual(code, 0)
        self.assertEqual(status_summary["grants"][0]["state"], "revoked")
        self.assertTrue(status_summary["grants"][0]["revoked"])

    def test_revoke_preserves_wrapper_and_list_shapes(self):
        base = {
            "version": 1, "grant_id": "g1", "operator": "alice",
            "device_id": HOST_DEVICE, "session_id": SESSION_ID,
            "index_digest": INDEX_DIGEST, "build_id": BUILD_ID,
            "variables": [KEY_KP], "expires_at": NOW_MS + 60_000,
            "max_writes": 2, "allow_flash": False, "revoked": False,
            "note": "x", "created_at": grant_cli._iso(NOW_MS),
        }
        wrapper_path = self.tmp / "wrapper.json"
        wrapper = {"grants": [base, {**base, "grant_id": "g2"}]}
        wrapper_path.write_text(json.dumps(wrapper, ensure_ascii=False),
                                encoding="utf-8")
        code, summary, _, _, _ = self.run_cli(
            ["revoke", "--file", str(wrapper_path), "--grant-id", "g2"])
        self.assertEqual(code, 0)
        self.assertEqual(summary["shape"], "wrapper")
        saved = json.loads(wrapper_path.read_text(encoding="utf-8"))
        self.assertIn("grants", saved)
        self.assertFalse(saved["grants"][0]["revoked"])
        self.assertTrue(saved["grants"][1]["revoked"])

        list_path = self.tmp / "list.json"
        list_path.write_text(json.dumps([base, {**base, "grant_id": "g2"}]),
                             encoding="utf-8")
        code, summary, _, _, _ = self.run_cli(
            ["revoke", "--file", str(list_path), "--grant-id", "g1"])
        self.assertEqual(code, 0)
        self.assertEqual(summary["shape"], "list")
        saved_list = json.loads(list_path.read_text(encoding="utf-8"))
        self.assertIsInstance(saved_list, list)
        self.assertTrue(saved_list[0]["revoked"])
        self.assertFalse(saved_list[1]["revoked"])

    def test_revoke_errors_leave_file_unchanged(self):
        path = self.make_grant_file()
        original = path.read_bytes()
        code, _, _, err, _ = self.run_cli(
            ["revoke", "--file", str(path), "--grant-id", "missing"])
        self.assertEqual(code, grant_cli.EXIT_NOT_FOUND)
        self.assertEqual(err["error"]["code"], "GRANT_NOT_FOUND")
        self.assertEqual(path.read_bytes(), original)

        bad = self.tmp / "bad.json"
        bad.write_text("{oops", encoding="utf-8")
        code, _, _, err, _ = self.run_cli(
            ["revoke", "--file", str(bad), "--grant-id", "g1"])
        self.assertEqual(code, grant_cli.EXIT_USAGE)
        self.assertEqual(err["error"]["code"], "INVALID_GRANT_FILE")
        self.assertEqual(bad.read_text(encoding="utf-8"), "{oops")

        dup_path = self.tmp / "dup.json"
        grant = json.loads(original.decode("utf-8"))
        dup_path.write_text(json.dumps([grant, grant]), encoding="utf-8")
        dup_original = dup_path.read_bytes()
        code, _, _, err, _ = self.run_cli(
            ["revoke", "--file", str(dup_path), "--grant-id", "g1"])
        self.assertEqual(code, grant_cli.EXIT_CONFLICT)
        self.assertEqual(err["error"]["code"], "AMBIGUOUS_GRANT_ID")
        self.assertEqual(dup_path.read_bytes(), dup_original)
        self.assert_no_temp_files()

    def test_status_with_audit_log_reports_used_and_halted(self):
        path = self.tmp / "multi.json"
        base = json.loads(self.make_grant_file().read_text(encoding="utf-8"))
        grants = [
            {**base, "grant_id": "g-ok"},
            {**base, "grant_id": "g-fail"},
            {**base, "grant_id": "g-pending"},
        ]
        path.write_text(json.dumps({"grants": grants}), encoding="utf-8")
        audit = self.tmp / "audit.jsonl"
        entries = [
            {"type": "write_attempt", "grant_id": "g-ok", "attempt_id": "a1"},
            {"type": "write_result", "grant_id": "g-ok", "attempt_id": "a1",
             "state": "verified", "code": ""},
            {"type": "write_attempt", "grant_id": "g-fail", "attempt_id": "a2"},
            {"type": "write_result", "grant_id": "g-fail", "attempt_id": "a2",
             "state": "failed", "code": "WRITE_FAILED"},
            {"type": "write_attempt", "grant_id": "g-pending", "attempt_id": "a3"},
        ]
        audit.write_text("\n".join(json.dumps(item) for item in entries) + "\n",
                         encoding="utf-8")
        ledger = Path(str(audit) + ".consumed.json")
        ledger.write_text(json.dumps({
            "version": 1,
            "grants": {
                "g-ok": {"consumed": 1, "halted": False},
                "g-fail": {"consumed": 1, "halted": False},
                "g-pending": {"consumed": 1, "halted": False},
            },
        }), encoding="utf-8")
        code, summary, _, _, err_text = self.run_cli([
            "status", "--file", str(path), "--audit-log", str(audit),
        ])
        self.assertEqual(code, 0, err_text)
        self.assertTrue(summary["audit_checked"])
        self.assertTrue(summary["audit_ok"])
        self.assertTrue(summary["ledger_ok"])
        by_id = {item["grant_id"]: item for item in summary["grants"]}
        self.assertEqual(by_id["g-ok"]["used_writes"], 1)
        self.assertEqual(by_id["g-ok"]["remaining_writes"], 2)
        self.assertEqual(by_id["g-ok"]["state"], "active")
        self.assertEqual(by_id["g-fail"]["state"], "halted")
        self.assertEqual(by_id["g-fail"]["halted_by"], "write_failed")
        self.assertEqual(by_id["g-pending"]["state"], "halted")
        self.assertEqual(by_id["g-pending"]["halted_by"], "missing_result")

    def test_status_with_corrupt_audit_and_ledger_mismatch(self):
        path = self.make_grant_file(grant_id="g1", max_writes=1)
        audit = self.tmp / "audit.jsonl"
        audit.write_text("not json\n", encoding="utf-8")
        code, summary, _, _, _ = self.run_cli([
            "status", "--file", str(path), "--audit-log", str(audit),
        ])
        self.assertEqual(code, 0)
        self.assertFalse(summary["audit_ok"])
        self.assertEqual(summary["grants"][0]["state"], "halted")
        self.assertEqual(summary["grants"][0]["halted_by"], "audit_error")

        # Audit has 0 attempts but ledger consumed 1 -> AUDIT_HISTORY_LOST.
        audit.write_text("", encoding="utf-8")
        ledger = Path(str(audit) + ".consumed.json")
        ledger.write_text(json.dumps({
            "version": 1, "grants": {"g1": {"consumed": 1, "halted": False}},
        }), encoding="utf-8")
        code, summary, _, _, _ = self.run_cli([
            "status", "--file", str(path), "--audit-log", str(audit),
        ])
        self.assertEqual(code, 0)
        self.assertFalse(summary["ledger_ok"])
        entry = summary["grants"][0]
        self.assertEqual(entry["state"], "halted")
        self.assertEqual(entry["halted_by"], "audit_history_lost")
        self.assertEqual(entry["used_writes"], 1)
        self.assertEqual(entry["remaining_writes"], 0)


class TokenAndHttpTests(GrantCliTestBase):
    def test_token_file_read_and_missing_empty_multiline_errors(self):
        token_file = self.tmp / "token.txt"
        token_file.write_text(SECRET_TOKEN + "\n", encoding="utf-8")
        code, summary, out_text, _, err_text = self.run_cli(
            self.create_argv("--dry-run", "--token-file", str(token_file)),
            client=StubClient())
        self.assertEqual(code, 0, err_text)
        self.assertNotIn(SECRET_TOKEN, out_text)
        self.assertNotIn(SECRET_TOKEN, err_text)

        missing = self.tmp / "missing.token"
        code, _, _, err, err_text = self.run_cli(
            self.create_argv("--dry-run", "--token-file", str(missing)),
            client=StubClient())
        self.assertEqual(code, grant_cli.EXIT_USAGE)
        self.assertEqual(err["error"]["code"], "TOKEN_FILE_UNREADABLE")
        self.assertIsNone(err.get("error", {}).get("details"))

        empty = self.tmp / "empty.token"
        empty.write_text(" \n", encoding="utf-8")
        code, _, _, err, _ = self.run_cli(
            self.create_argv("--dry-run", "--token-file", str(empty)),
            client=StubClient())
        self.assertEqual(code, grant_cli.EXIT_USAGE)
        self.assertEqual(err["error"]["code"], "TOKEN_FILE_EMPTY")

        multiline = self.tmp / "multi.token"
        multiline.write_text(f"{SECRET_TOKEN}\nsecond-line-secret", encoding="utf-8")
        code, _, _, err, err_text = self.run_cli(
            self.create_argv("--dry-run", "--token-file", str(multiline)),
            client=StubClient())
        self.assertEqual(code, grant_cli.EXIT_USAGE)
        self.assertEqual(err["error"]["code"], "TOKEN_FILE_INVALID")
        self.assertNotIn(SECRET_TOKEN, err_text)
        self.assertNotIn("second-line-secret", err_text)

    def test_env_token_used_and_never_printed_in_success_or_error(self):
        code, _, out_text, _, err_text = self.run_cli(
            self.create_argv(), client=StubClient(),
            env={"TOKEN": SECRET_TOKEN})
        self.assertEqual(code, 0, err_text)
        self.assertNotIn(SECRET_TOKEN, out_text)
        self.assertNotIn(SECRET_TOKEN, err_text)
        self.assertNotIn(SECRET_TOKEN, self.out.read_text(encoding="utf-8"))

        client = StubClient(errors={
            ("GET", "/api/v1/workspace"): grant_cli.GatewayHttpError(
                403, "GET", "/api/v1/workspace",
                detail=f"forbidden token={SECRET_TOKEN}"),
        })
        out = self.tmp / "err.json"
        code, _, _, err, err_text = self.run_cli([
            "create", "--device-id", HOST_DEVICE, "--operator", "alice",
            "--variable-name", "speed_pid.kp", "--out", str(out),
        ], client=client, env={"SMARTCAR_MCP_TOKEN": SECRET_TOKEN})
        self.assertEqual(code, grant_cli.EXIT_ERROR)
        self.assertEqual(err["error"]["code"], "GATEWAY_FORBIDDEN")
        self.assertNotIn(SECRET_TOKEN, err_text)
        self.assertIn("<redacted>", err_text)
        self.assertFalse(out.exists())

    def test_token_file_and_ca_without_ca_file_errors(self):
        code, _, _, err, _ = self.run_cli(
            self.create_argv("--dry-run", "--ca", str(self.tmp / "no-ca.crt")),
            client=StubClient())
        self.assertEqual(code, grant_cli.EXIT_USAGE)
        self.assertEqual(err["error"]["code"], "CA_NOT_FOUND")

    def test_invalid_base_url_and_timeout_rejected(self):
        for bad in ("ftp://127.0.0.1:8765", "http://user:pass@127.0.0.1:8765",
                    "http://127.0.0.1:8765?x=1", "not-a-url"):
            code, _, _, err, _ = self.run_cli(
                self.create_argv("--dry-run", "--base-url", bad),
                client=StubClient())
            self.assertEqual(code, grant_cli.EXIT_USAGE, bad)
            self.assertEqual(err["error"]["code"], "INVALID_BASE_URL")
        code, _, _, err, _ = self.run_cli(
            self.create_argv("--dry-run", "--timeout", "0"), client=StubClient())
        self.assertEqual(code, grant_cli.EXIT_USAGE)
        self.assertEqual(err["error"]["code"], "INVALID_TIMEOUT")

    def test_permission_chmod_best_effort_and_no_temp_leftovers(self):
        with mock.patch.object(grant_cli, "_chmod_private",
                               side_effect=[True, True]) as mocked:
            code, summary, _, _, err_text = self.run_cli(
                self.create_argv(), client=StubClient())
        self.assertEqual(code, 0, err_text)
        self.assertEqual(mocked.call_count, 2)
        self.assertTrue(summary["permission"]["best_effort"])
        self.assertIn("0600", summary["permission"]["note"])
        self.assertIn("ACL", summary["permission"]["note"])
        self.assertTrue(self.out.is_file())
        self.assert_no_temp_files()

    @unittest.skipIf(os.name == "nt", "POSIX mode bits are not meaningful on Windows")
    def test_output_file_mode_is_0600_on_posix(self):
        code, _, _, _, err_text = self.run_cli(
            self.create_argv(), client=StubClient())
        self.assertEqual(code, 0, err_text)
        self.assertEqual(stat.S_IMODE(os.stat(self.out).st_mode), 0o600)

    def test_sigil_permissions_hint_and_redacted_dry_run_summary(self):
        code, summary, out_text, _, err_text = self.run_cli(
            self.create_argv("--dry-run"), client=StubClient(),
            env={"SMARTCAR_MCP_TOKEN": SECRET_TOKEN})
        self.assertEqual(code, 0, err_text)
        self.assertIn("0600", summary["permission"]["note"])
        self.assertIn("不提供额外安全加固", summary["permission"]["note"])
        self.assertNotIn(SECRET_TOKEN, out_text)


class LoopbackHttpTests(GrantCliTestBase):
    """Exercise the real stdlib urllib client against a local 127.0.0.1 server."""

    @classmethod
    def setUpClass(cls):
        cls.seen = []
        cls.auth_headers = []
        cls.mode = {"unauthorized": False}
        test_cls = cls

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                test_cls.seen.append((self.command, self.path))
                test_cls.auth_headers.append(self.headers.get("Authorization"))
                if test_cls.mode["unauthorized"]:
                    payload = {"detail": f"bad token {test_cls.token_value}"}
                    body = json.dumps(payload).encode("utf-8")
                    self.send_response(401)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if self.path == "/api/v1/devices":
                    payload = [make_device(HOST_DEVICE)]
                elif self.path == "/api/v1/workspace":
                    payload = make_workspace([make_device(HOST_DEVICE)])
                elif self.path == f"/api/v1/indexes/{INDEX_DIGEST}":
                    payload = make_index()
                else:
                    payload = {"detail": "Not Found"}
                    body = json.dumps(payload).encode("utf-8")
                    self.send_response(404)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format, *args):  # noqa: A002
                pass

        cls.token_value = SECRET_TOKEN
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base_url = f"http://127.0.0.1:{cls.server.server_address[1]}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=5)

    def setUp(self):
        super().setUp()
        type(self).seen.clear()
        type(self).auth_headers.clear()
        type(self).mode["unauthorized"] = False

    def test_loopback_create_sends_bearer_from_token_file_and_redacts(self):
        token_file = self.tmp / "edge.token"
        token_file.write_text(SECRET_TOKEN + "\n", encoding="utf-8")
        code, summary, out_text, err_json, err_text = self.run_cli([
            "create", "--base-url", self.base_url,
            "--token-file", str(token_file),
            "--device-id", HOST_DEVICE, "--operator", "alice",
            "--variable-name", "speed_pid.kp", "--max-writes", "1",
            "--ttl-seconds", "60", "--out", str(self.out),
        ], client=None)
        self.assertEqual(code, 0, err_text)
        self.assertIsNone(err_json)
        self.assertEqual(type(self).seen, [
            ("GET", "/api/v1/devices"),
            ("GET", "/api/v1/workspace"),
            ("GET", f"/api/v1/indexes/{INDEX_DIGEST}"),
        ])
        self.assertEqual(type(self).auth_headers,
                         [f"Bearer {SECRET_TOKEN}"] * 3)
        self.assertNotIn(SECRET_TOKEN, out_text)
        self.assertNotIn(SECRET_TOKEN, err_text)
        self.assertNotIn(SECRET_TOKEN, self.out.read_text(encoding="utf-8"))
        self.assertEqual(summary["grant"]["variables"], [KEY_KP])

    def test_loopback_401_error_redacts_token(self):
        type(self).mode["unauthorized"] = True
        token_file = self.tmp / "edge.token"
        token_file.write_text(SECRET_TOKEN + "\n", encoding="utf-8")
        code, _, out_text, err, err_text = self.run_cli([
            "create", "--base-url", self.base_url,
            "--token-file", str(token_file),
            "--device-id", HOST_DEVICE, "--operator", "alice",
            "--variable-name", "speed_pid.kp", "--out", str(self.out),
        ], client=None)
        self.assertEqual(code, grant_cli.EXIT_ERROR)
        self.assertEqual(err["error"]["code"], "GATEWAY_FORBIDDEN")
        self.assertNotIn(SECRET_TOKEN, out_text)
        self.assertNotIn(SECRET_TOKEN, err_text)
        self.assertIn("<redacted>", err_text)
        self.assertFalse(self.out.exists())


class ParserAndHelpTests(GrantCliTestBase):
    def test_unknown_option_and_missing_required_exit_2(self):
        code, _, _, err, _ = self.run_cli(["create", "--no-such-option"])
        self.assertEqual(code, grant_cli.EXIT_USAGE)
        self.assertEqual(err["error"]["code"], "USAGE")
        code, _, _, err, _ = self.run_cli(["revoke", "--file", "x"])
        self.assertEqual(code, grant_cli.EXIT_USAGE)
        self.assertEqual(err["error"]["code"], "USAGE")
        code, _, _, err, _ = self.run_cli(["status"])
        self.assertEqual(code, grant_cli.EXIT_USAGE)
        self.assertEqual(err["error"]["code"], "USAGE")

    def test_help_and_version_return_zero(self):
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            code = grant_cli.main(["--help"])
        self.assertEqual(code, 0)
        self.assertIn("create", stdout.getvalue())
        self.assertIn("revoke", stdout.getvalue())
        self.assertIn("status", stdout.getvalue())
        self.assertIn("--token-file", stdout.getvalue())
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            code = grant_cli.main(["--version"])
        self.assertEqual(code, 0)
        self.assertIn("1.0.0", stdout.getvalue())

    def test_grant_tool_never_imports_or_calls_write_tool(self):
        source = (ROOT / "tools" / "mcp_grant.py").read_text(encoding="utf-8")
        self.assertNotIn("smartcar_write_parameters(", source)
        self.assertNotIn('"action": "write"', source)
        self.assertNotIn('"persist": true', source)
        # Only GET is used in the HTTP client for gateway operations.
        self.assertIn('gateway_get(client, "/api/v1/devices")', source)
        self.assertIn('gateway_get(client, "/api/v1/workspace")', source)
        self.assertNotIn('"POST"', source)


if __name__ == "__main__":
    unittest.main()
