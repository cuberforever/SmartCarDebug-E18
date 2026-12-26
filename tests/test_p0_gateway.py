"""P0 gateway regressions: preflight, health and local A/B/C index paths."""

from __future__ import annotations

from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
import warnings

warnings.filterwarnings("ignore", message=r"Using `httpx` with `starlette\.testclient` is deprecated.*")
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "gateway") not in sys.path:
    sys.path.insert(0, str(ROOT / "gateway"))

from smartcar_debug import __version__  # noqa: E402
from smartcar_debug.app import create_app  # noqa: E402
from smartcar_debug.preflight import check_settings  # noqa: E402
from smartcar_debug.settings import Settings  # noqa: E402

AXF = ROOT / "E18" / "out" / "E18" / "e18_freertos_debug" / "E18.axf"
TOKEN = "p0-regression-token"
TOKEN_HASH = sha256(TOKEN.encode()).hexdigest()


def edge_settings(data_dir: Path, *, demo: bool = False, pairing: dict | None = None) -> Settings:
    return Settings(
        mode="edge",
        listen="127.0.0.1",
        port=8877,
        data_dir=data_dir,
        name="edge-test",
        edge_id="edge-test",
        demo=demo,
        serial_port="",
        pairing=pairing or {},
    )


class PreflightTests(unittest.TestCase):
    def test_host_demo_config_is_ok(self):
        with tempfile.TemporaryDirectory() as temp:
            settings = Settings(mode="host", data_dir=Path(temp) / "host", demo=True)
            result = check_settings(settings)
            self.assertTrue(result["ok"], result["errors"])
            self.assertEqual(result["mode"], "host")
            self.assertIn("version", result)

    def test_edge_demo_reports_loopback_warning(self):
        with tempfile.TemporaryDirectory() as temp:
            settings = edge_settings(Path(temp) / "edge", demo=True)
            result = check_settings(settings)
            self.assertTrue(result["ok"], result["errors"])
            self.assertTrue(any("回环" in item for item in result["warnings"]))

    def test_edge_placeholders_and_bad_pairing_are_errors(self):
        with tempfile.TemporaryDirectory() as temp:
            settings = Settings(
                mode="edge",
                listen="127.0.0.1",
                port=8877,
                data_dir=Path(temp) / "edge",
                edge_id="edge-test",
                serial_port="REPLACE_WITH_ACTUAL_DEVICE",
                pairing={"host": "not-a-sha256"},
            )
            result = check_settings(settings)
            self.assertFalse(result["ok"])
            errors = "\n".join(result["errors"])
            self.assertIn("serial_port", errors)
            self.assertIn("pairing", errors)

    def test_host_remote_ca_must_be_readable(self):
        with tempfile.TemporaryDirectory() as temp:
            settings = Settings(
                mode="host",
                listen="127.0.0.1",
                data_dir=Path(temp) / "host",
                remote_ca=str(Path(temp) / "missing-ca.crt"),
            )
            result = check_settings(settings)
            self.assertFalse(result["ok"])
            self.assertTrue(any("remote_ca" in item for item in result["errors"]))

    def test_config_path_is_recorded(self):
        with tempfile.TemporaryDirectory() as temp:
            config = Path(temp) / "host.toml"
            data_dir = Path(temp) / "data"
            config.write_text(
                'mode = "host"\nlisten = "127.0.0.1"\nport = 8877\n'
                f'data_dir = "{data_dir.as_posix()}"\n',
                encoding="utf-8",
            )
            settings = Settings.load(config)
            self.assertEqual(Path(settings.config_path), config.resolve())
            result = check_settings(settings)
            self.assertEqual(Path(result["config_path"]), config.resolve())

    def test_check_config_cli_returns_json(self):
        with tempfile.TemporaryDirectory() as temp:
            config = Path(temp) / "host.toml"
            data_dir = Path(temp) / "data"
            config.write_text(
                'mode = "host"\nlisten = "127.0.0.1"\nport = 8877\n'
                f'data_dir = "{data_dir.as_posix()}"\n',
                encoding="utf-8",
            )
            env = dict(os.environ, PYTHONPATH=str(ROOT / "gateway"))
            result = subprocess.run(
                [sys.executable, "-m", "smartcar_debug", "--check-config", "--config", str(config)],
                cwd=ROOT, env=env, capture_output=True, text=True, encoding="utf-8", errors="replace",
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            payload = json.loads(result.stdout)
            self.assertTrue(payload["ok"], payload["errors"])
            self.assertEqual(Path(payload["config_path"]), config.resolve())


class IndexPathTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not AXF.is_file():
            raise unittest.SkipTest(f"missing AXF: {AXF}")
        cls.artifact = AXF.read_bytes()

    def test_host_parses_axf_and_records_one_parse(self):
        with tempfile.TemporaryDirectory() as temp:
            app = create_app(Settings(mode="host", data_dir=Path(temp) / "host"))
            with TestClient(app) as client:
                response = client.post("/api/v1/indexes/elf", content=self.artifact)
                self.assertEqual(response.status_code, 200, response.text)
                digest = response.json()["digest"]
                self.assertEqual(client.get("/api/v1/health").json()["parses"], 1)
                self.assertEqual(client.get(f"/api/v1/indexes/{digest}").json()["digest"], digest)

    def test_edge_requires_pairing_for_upload(self):
        with tempfile.TemporaryDirectory() as temp:
            app = create_app(edge_settings(Path(temp) / "edge", pairing={"pc": TOKEN_HASH}))
            with TestClient(app, base_url="https://testserver", client=("203.0.113.10", 50000)) as client:
                self.assertEqual(client.post("/api/v1/indexes/elf", content=self.artifact).status_code, 403)
                wrong = client.post("/api/v1/indexes/elf", content=self.artifact,
                                    headers={"Authorization": "Bearer wrong"})
                self.assertEqual(wrong.status_code, 403)
                cross_origin = client.post("/api/v1/indexes/elf", content=self.artifact, headers={
                    "Authorization": f"Bearer {TOKEN}", "Origin": "https://evil.example",
                })
                self.assertEqual(cross_origin.status_code, 403)
                self.assertEqual(client.post("/api/v1/indexes/elf", content=self.artifact, headers={
                    "Authorization": f"Bearer {TOKEN}",
                }).status_code, 200)
                self.assertEqual(client.get("/api/v1/health").json()["parses"], 1)

    def test_edge_duplicate_upload_reuses_parsed_index(self):
        with tempfile.TemporaryDirectory() as temp:
            app = create_app(edge_settings(Path(temp) / "edge", pairing={"pc": TOKEN_HASH}))
            headers = {"Authorization": f"Bearer {TOKEN}"}
            with TestClient(app, base_url="https://testserver", client=("203.0.113.10", 50000)) as client:
                first = client.post("/api/v1/indexes/elf", content=self.artifact, headers=headers)
                second = client.post("/api/v1/indexes/elf", content=self.artifact, headers=headers)
                self.assertEqual(first.status_code, 200, first.text)
                self.assertEqual(second.status_code, 200, second.text)
                self.assertEqual(first.json()["digest"], second.json()["digest"])
                self.assertEqual(client.get("/api/v1/health").json()["parses"], 1)

    def test_host_and_edge_parse_same_portable_digest(self):
        with tempfile.TemporaryDirectory() as temp:
            host = create_app(Settings(mode="host", data_dir=Path(temp) / "host"))
            with TestClient(host) as client:
                index = client.post("/api/v1/indexes/elf", content=self.artifact).json()
            edge = create_app(edge_settings(Path(temp) / "edge", pairing={"pc": TOKEN_HASH}))
            headers = {"Authorization": f"Bearer {TOKEN}"}
            with TestClient(edge, base_url="https://testserver", client=("203.0.113.10", 50000)) as client:
                imported = client.post(
                    "/api/v1/indexes/import", content=json.dumps(index).encode("utf-8"),
                    headers={**headers, "Content-Type": "application/json"},
                )
                self.assertEqual(imported.status_code, 200, imported.text)
                self.assertEqual(imported.json()["digest"], index["digest"])
                self.assertEqual(client.get("/api/v1/health").json()["parses"], 0)

    def test_edge_unpaired_cannot_list_ports(self):
        with tempfile.TemporaryDirectory() as temp:
            app = create_app(edge_settings(Path(temp) / "edge", pairing={"pc": TOKEN_HASH}))
            with TestClient(app, base_url="https://testserver", client=("203.0.113.10", 50000)) as client:
                self.assertEqual(client.get("/api/v1/ports").status_code, 403)


class ConnectivityFieldTests(unittest.TestCase):
    def test_health_exposes_instance_version_ca_and_managed_state(self):
        with tempfile.TemporaryDirectory() as temp:
            app = create_app(Settings(mode="host", data_dir=Path(temp) / "host", demo=True))
            with TestClient(app) as client:
                payload = client.get("/api/v1/health").json()
                self.assertTrue(payload["instance_id"])
                self.assertEqual(payload["version"], __version__)
                self.assertIn("config_path", payload)
                self.assertIn("tls", payload)
                self.assertIn("remote_ca", payload)
                self.assertEqual(payload["managed"]["state"], "disabled")
                snapshot = client.get("/api/v1/workspace").json()
                self.assertEqual(snapshot["managed"]["state"], "disabled")

    def test_managed_recover_rejects_host_without_remote(self):
        with tempfile.TemporaryDirectory() as temp:
            app = create_app(Settings(mode="host", data_dir=Path(temp) / "host"))
            with TestClient(app) as client:
                response = client.post("/api/v1/managed/recover", json={})
                self.assertEqual(response.status_code, 422)

    def test_managed_recover_rejects_demo_edge(self):
        with tempfile.TemporaryDirectory() as temp:
            app = create_app(edge_settings(Path(temp) / "edge", demo=True))
            with TestClient(app) as client:
                response = client.post("/api/v1/managed/recover", json={})
                self.assertEqual(response.status_code, 422)

    def test_edge_managed_retry_state_and_recover_endpoint(self):
        with tempfile.TemporaryDirectory() as temp:
            settings = Settings(
                mode="edge",
                listen="127.0.0.1",
                port=8877,
                data_dir=Path(temp) / "edge",
                edge_id="edge-test",
                serial_port=str(Path(temp) / "no-such-serial-device"),
            )
            app = create_app(settings)
            with TestClient(app) as client:
                state = {}
                deadline = time.monotonic() + 4
                while time.monotonic() < deadline:
                    state = client.get("/api/v1/workspace").json()["managed"]
                    if state["state"] == "retrying":
                        break
                    time.sleep(0.1)
                self.assertEqual(state["state"], "retrying")
                self.assertEqual(state["attempts"], 1)
                self.assertTrue(state["last_error"])
                self.assertGreater(state["retry_in_ms"], 0)
                response = client.post("/api/v1/managed/recover", json={})
                self.assertEqual(response.status_code, 200, response.text)
                self.assertIn(response.json()["state"], {"connecting", "retrying"})
                self.assertFalse(response.json()["paused"])


if __name__ == "__main__":
    unittest.main()
